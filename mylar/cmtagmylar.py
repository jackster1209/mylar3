# This script was initially based from Manders2600 Script with the use of the awesome ComicTagger.
# Modified, so Mylar just can pass in relevant information instead of querying CV for it to do it's magic.


import os, errno
import sys
import re
import glob
import shlex
import platform
import shutil
import tempfile
import time
import zipfile
import subprocess
import xml.etree.ElementTree as ET
import rarfile
if not hasattr(rarfile, 'RarFile'):
    # The bundled dependency is laid out as ``rarfile/rarfile.py`` with an
    # empty package initializer, which otherwise shadows the installed module.
    from rarfile import rarfile as rarfile
from PIL import Image
from packaging.version import parse as parse_version
from subprocess import CalledProcessError, check_output
import mylar

from mylar import logger, notifiers
from mylar.release_identity import normalize_series


_RARFILE_ERROR = getattr(rarfile, 'Error', Exception)


COMICVINE_BACKOFF_SECONDS = 15 * 60
_comicvine_backoff_until = 0
_comictagger_versions = {}
_COMICVINE_URL_ISSUE_RE = re.compile(
    r'(?:^|/)4000-(?P<issue_id>\d+)(?:/|$)',
    flags=re.IGNORECASE,
)
_COMICVINE_URN_ISSUE_RE = re.compile(
    r'\burn:comicvine:4000-(?P<issue_id>\d+)\b',
    flags=re.IGNORECASE,
)
_COMICVINE_NOTES_ISSUE_RE = re.compile(
    r'using info from comic\s*vine.*?\[Issue ID (?P<issue_id>\d+)\]',
    flags=re.IGNORECASE,
)


def _sanitize_comictagger_output(output):
    """Keep provider credentials out of logs and notifications."""
    return re.sub(
        r'([?&](?:api_key|apikey)=)[^&\s]+',
        r'\1REDACTED',
        str(output),
        flags=re.IGNORECASE,
    )


def _comicvine_rate_limited(output):
    output = str(output)
    return (
        '420 Client Error' in output
        and 'comicvine.gamespot.com/api' in output
    )


def _start_comicvine_backoff(now=None, seconds=COMICVINE_BACKOFF_SECONDS):
    global _comicvine_backoff_until
    if now is None:
        now = time.time()
    _comicvine_backoff_until = max(_comicvine_backoff_until, now + seconds)


def _comicvine_backoff_active(now=None):
    if now is None:
        now = time.time()
    return now < _comicvine_backoff_until


def _comictagger_version(comictagger_cmd):
    cached = _comictagger_versions.get(comictagger_cmd)
    if cached is not None:
        return cached
    output = subprocess.check_output(
        [sys.executable, comictagger_cmd, '--version'],
        stderr=subprocess.STDOUT,
    )
    version_end = str(output).find('[')
    version = re.sub('[^0-9]', '', str(output)[:version_end])
    cached = (output, version)
    _comictagger_versions[comictagger_cmd] = cached
    return cached


def _requires_archive_conversion(filename):
    return not str(filename).lower().endswith('.cbz')


def _normalize_mislabeled_zip(filepath):
    """Give a ZIP payload mislabeled as CBR its truthful CBZ extension."""
    root, extension = os.path.splitext(str(filepath))
    if extension.lower() != '.cbr' or not zipfile.is_zipfile(filepath):
        return filepath

    cbz_path = root + '.cbz'
    if os.path.lexists(cbz_path):
        raise FileExistsError(
            'Refusing to replace existing normalized archive: %s' % cbz_path
        )
    os.rename(filepath, cbz_path)
    return cbz_path


def _normalize_mislabeled_rar(filepath):
    """Give a validated RAR payload mislabeled as CBZ its truthful extension."""
    root, extension = os.path.splitext(str(filepath))
    if extension.lower() != '.cbz' or zipfile.is_zipfile(filepath):
        return filepath
    try:
        members = _safe_rar_image_members(filepath)
    except Exception:
        return filepath
    if len(members) < 4:
        return filepath

    cbr_path = root + '.cbr'
    if os.path.lexists(cbr_path):
        raise FileExistsError(
            'Refusing to replace existing normalized archive: %s' % cbr_path
        )
    os.rename(filepath, cbr_path)
    return cbr_path


_RAR_IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif')
_RAR_FATAL_OUTPUT = (
    'crc failed', 'checksum error', 'unexpected end of archive',
    'data error', 'packed data checksum error',
)


def _safe_rar_image_members(filepath):
    """Return bounded image members only when every RAR path is safe."""
    members = []
    with rarfile.RarFile(filepath, mode='r') as archive:
        for info in archive.infolist():
            name = str(info.filename or '').replace('\\', '/')
            parts = [part for part in name.split('/') if part not in ('', '.')]
            if (
                name.startswith('/')
                or any(part == '..' for part in parts)
                or (parts and ':' in parts[0])
            ):
                raise ValueError('unsafe RAR member path: %s' % name)
            if not info.is_dir() and name.casefold().endswith(
                _RAR_IMAGE_EXTENSIONS
            ):
                members.append(name)
    return members


def _fallback_rar_to_cbz(filepath, unrar_cmd=None):
    """Convert a fully decodable RAR when ComicTagger rejects its wrapper.

    Some otherwise valid comic RARs use an SFX prefix or return a warning code
    for legacy filename encoding.  Accept those only when every advertised
    page is safely extracted and fully decoded, then atomically publish a CBZ.
    """
    filepath = str(filepath)
    if not filepath.casefold().endswith('.cbr') or not os.path.isfile(filepath):
        return None
    try:
        expected_images = _safe_rar_image_members(filepath)
    except (OSError, _RARFILE_ERROR, ValueError):
        return None
    if len(expected_images) < 4:
        return None

    command = (
        unrar_cmd
        or getattr(mylar.CONFIG, 'UNRAR_CMD', None)
        or shutil.which('unrar')
    )
    if not command:
        return None

    parent = os.path.dirname(filepath)
    extraction_root = tempfile.mkdtemp(prefix='mylar_rar_', dir=parent)
    cbz_path = os.path.splitext(filepath)[0] + '.cbz'
    temporary_cbz = cbz_path + '.tmp'
    try:
        if os.path.lexists(cbz_path) or os.path.lexists(temporary_cbz):
            return None
        result = subprocess.run(
            [str(command), 'x', '-o+', '-p-', filepath, extraction_root + os.sep],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
        output = str(result.stdout or '').casefold()
        if (
            result.returncode not in (0, 3)
            or any(message in output for message in _RAR_FATAL_OUTPUT)
        ):
            return None

        extracted_images = []
        for root, _, filenames in os.walk(extraction_root):
            for filename in filenames:
                path = os.path.join(root, filename)
                if not path.casefold().endswith(_RAR_IMAGE_EXTENSIONS):
                    continue
                try:
                    with Image.open(path) as image:
                        image.verify()
                except Exception:
                    return None
                extracted_images.append(path)
        if len(extracted_images) != len(expected_images):
            return None

        with zipfile.ZipFile(
            temporary_cbz, mode='w', compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for path in sorted(extracted_images):
                archive.write(path, os.path.relpath(path, extraction_root))
        with zipfile.ZipFile(temporary_cbz, mode='r') as archive:
            if archive.testzip() is not None:
                return None
        os.replace(temporary_cbz, cbz_path)
        return cbz_path
    finally:
        if os.path.exists(temporary_cbz):
            os.unlink(temporary_cbz)
        shutil.rmtree(extraction_root, ignore_errors=True)


def _metadata_value(value):
    """Escape one value for ComicTagger's caret-delimited -m syntax."""
    return str(value).replace('^', '^^').replace(',', '^,').replace('=', '^=')


def _local_metadata_line(metadata, cvers, rorder, arating):
    """Build core ComicInfo metadata without an online provider lookup."""
    fields = []
    for name in (
        'series', 'issue', 'issueCount', 'year', 'month', 'day',
        'publisher', 'title', 'volume', 'web', 'notes',
    ):
        value = metadata.get(name)
        if value in (None, '', 'None', '00', '0000'):
            continue
        tag_name = 'webLink' if name == 'web' else name
        fields.append('%s=%s' % (tag_name, _metadata_value(value)))

    if not any(field.startswith('volume=') for field in fields):
        fields.append(cvers)
    fields.extend((rorder, arating))
    return ', '.join(fields)


def _local_metadata_notes(issueid):
    """Stamp a provider-qualified ComicVine issue identifier."""
    return (
        'Tagged by Mylar using info from comicvine '
        '[Issue ID %s] urn:comicvine:4000-%s'
    ) % (issueid, issueid)


def _local_metadata_web(issueid):
    """Return the canonical ComicVine issue URL for local metadata."""
    return 'https://comicvine.gamespot.com/issue/4000-%s/' % issueid


def local_metadata_series(series, annual=False):
    """Return the canonical local series name for issue or annual metadata."""
    series = str(series or '').strip()
    if annual and 'annual' not in series.casefold():
        return '%s Annual' % series
    return series


def _normalized_issue_number(value):
    value = str(value or '').strip()
    if re.match(r'^\d+$', value):
        return str(int(value))
    if re.match(r'^\d+\.\d+$', value):
        whole, fractional = value.split('.', 1)
        fractional = fractional.rstrip('0')
        normalized = str(int(whole))
        return '%s.%s' % (normalized, fractional) if fractional else normalized
    return value.casefold()


def _normalized_comicinfo_series(value):
    """Ignore ComicTagger's trailing volume year when comparing Series."""
    value = re.sub(r'\s+\((?:19|20)\d{2}\)\s*$', '', str(value or ''))
    return normalize_series(value)


def _comicvine_issue_ids(root):
    """Return explicit ComicVine issue identifiers from ComicInfo.xml."""
    issue_ids = set()
    for field, patterns in (
        ('Web', (_COMICVINE_URL_ISSUE_RE,)),
        (
            'Notes',
            (
                _COMICVINE_URN_ISSUE_RE,
                _COMICVINE_NOTES_ISSUE_RE,
            ),
        ),
    ):
        value = root.findtext(field) or ''
        for pattern in patterns:
            issue_ids.update(
                match.group('issue_id') for match in pattern.finditer(value)
            )
    return issue_ids


def validate_tagged_archive(
    path,
    expected_series=None,
    expected_issue=None,
    expected_issue_id=None,
):
    """Prove a locally tagged CBZ is readable and contains matching metadata."""
    try:
        with zipfile.ZipFile(path, 'r') as archive:
            corrupt_member = archive.testzip()
            if corrupt_member is not None:
                return False, 'CRC failure in %s' % corrupt_member
            comicinfo_names = [
                name
                for name in archive.namelist()
                if name.rsplit('/', 1)[-1].casefold() == 'comicinfo.xml'
            ]
            comicinfo_name = next(
                (
                    name
                    for name in comicinfo_names
                    if name.casefold() == 'comicinfo.xml'
                ),
                comicinfo_names[0] if comicinfo_names else None,
            )
            if comicinfo_name is None:
                return False, 'ComicInfo.xml is missing'
            root = ET.fromstring(archive.read(comicinfo_name))
    except (OSError, zipfile.BadZipFile, ET.ParseError) as error:
        return False, str(error)

    actual_series = (root.findtext('Series') or '').strip()
    actual_issue = (root.findtext('Number') or '').strip()
    if not actual_series or not actual_issue:
        return False, 'ComicInfo.xml is missing Series or Number'
    if (
        expected_series is not None
        and _normalized_comicinfo_series(actual_series)
        != _normalized_comicinfo_series(expected_series)
    ):
        return False, 'ComicInfo series mismatch: %s' % actual_series
    if (
        expected_issue is not None
        and _normalized_issue_number(actual_issue)
        != _normalized_issue_number(expected_issue)
    ):
        return False, 'ComicInfo issue mismatch: %s' % actual_issue
    if expected_issue_id is not None:
        expected_issue_id = str(expected_issue_id).strip()
        comicvine_issue_ids = _comicvine_issue_ids(root)
        if comicvine_issue_ids != {expected_issue_id}:
            if comicvine_issue_ids:
                return False, (
                    'ComicInfo ComicVine issue mismatch: expected %s, found %s'
                    % (
                        expected_issue_id,
                        ', '.join(sorted(comicvine_issue_ids)),
                    )
                )
            return False, 'ComicInfo ComicVine issue ID is missing'
    return True, 'valid'


def needs_local_metadata_repair(
    path,
    expected_series=None,
    expected_issue=None,
    expected_issue_id=None,
):
    """Return whether an on-disk issue needs conversion or core metadata."""
    if not path or not os.path.isfile(path) or not str(path).lower().endswith('.cbz'):
        return True
    valid, _ = validate_tagged_archive(
        path,
        expected_series=expected_series,
        expected_issue=expected_issue,
        expected_issue_id=expected_issue_id,
    )
    return not valid


def run(dirName, nzbName=None, issueid=None, comversion=None, manual=None, filename=None, module=None, manualmeta=False, readingorder=None, agerating=None, local_metadata=None):
    if module is None:
        module = ''
    module += '[META-TAGGER]'

    logger.fdebug(module + ' dirName:' + dirName)
    if (
        local_metadata is None
        and _comicvine_backoff_active()
        and not mylar.CONFIG.CBR2CBZ_ONLY
    ):
        logger.fdebug(
            '%s Skipping metadata while the ComicVine rate-limit backoff is active.'
            % module
        )
        return 'fail'

    # 2015-11-23: Recent CV API changes restrict the rate-limit to 1 api request / second.
    # ComicTagger has to be included now with the install as a timer had to be added to allow for the 1/second rule.
    comictagger_cmd = os.path.join(mylar.CMTAGGER_PATH, 'comictagger.py')
    logger.fdebug('ComicTagger Path location for internal comictagger.py set to : ' + comictagger_cmd)

    # Force mylar to use cmtagger_path = mylar.PROG_DIR to force the use of the included lib.

    logger.fdebug(module + ' Filename is : ' + filename)

    filepath = filename
    og_filepath = filepath
    try:
        filename = os.path.split(filename)[1]   # just the filename itself
    except:
        logger.warn('Unable to detect filename within directory - I am aborting the tagging. You best check things out.')
        sendnotify("Error - Unable to detect filename within directory. Tagging aborted.", filename, module)
        return "fail"

    #make use of temporary file location in order to post-process this to ensure that things don't get hammered when converting
    new_filepath = None
    new_folder = None
    try:
        import tempfile
        logger.fdebug('Filepath: %s' %filepath)
        logger.fdebug('Filename: %s' %filename)
        new_folder = tempfile.mkdtemp(prefix='mylar_', dir=mylar.CONFIG.CACHE_DIR) #prefix, suffix, dir
        os.chmod(new_folder, 0o777)
        logger.fdebug('New_Folder: %s' % new_folder)
        new_filepath = os.path.join(new_folder, filename)
        logger.fdebug('New_Filepath: %s' % new_filepath)
        if mylar.CONFIG.FILE_OPTS == 'copy' and manualmeta == False:
            shutil.copy(filepath, new_filepath)
        else:
            shutil.copy(filepath, new_filepath)
        filepath = _normalize_mislabeled_zip(new_filepath)
        filepath = _normalize_mislabeled_rar(filepath)
        if filepath != new_filepath:
            logger.info(
                '%s Normalized mislabeled comic archive to %s'
                % (module, os.path.basename(filepath))
            )
            new_filepath = filepath
            filename = os.path.basename(filepath)
        original_perms = os.stat(filepath).st_mode
    except Exception as e:
        logger.warn('%s Unexpected Error: %s [%s]' % (module, sys.exc_info()[0], e))
        logger.warn(module + ' Unable to create temporary directory to perform meta-tagging. Processing without metatagging.')
        sendnotify("Error - Unable to create temporary directory to perform meta-tagging. Processing without metatagging.", filename, module)
        tidyup(og_filepath, new_filepath, new_folder, manualmeta)
        return "fail"

    ## Sets up other directories ##
    scriptname = os.path.basename(sys.argv[0])
    downloadpath = os.path.abspath(dirName)
    sabnzbdscriptpath = os.path.dirname(sys.argv[0])
    comicpath = new_folder

    logger.fdebug(module + ' Paths / Locations:')
    logger.fdebug(module + ' scriptname : ' + scriptname)
    logger.fdebug(module + ' downloadpath : ' + downloadpath)
    logger.fdebug(module + ' sabnzbdscriptpath : ' + sabnzbdscriptpath)
    logger.fdebug(module + ' comicpath : ' + comicpath)
    logger.fdebug(module + ' Running the ComicTagger Add-on for Mylar')


    ##set up default comictagger options here.
    #used for cbr - to - cbz conversion
    #depending on copy/move - eitehr we retain the rar or we don't.
    if mylar.CONFIG.FILE_OPTS == 'move':
        cbr2cbzoptions = ["--configfolder", mylar.CONFIG.CT_SETTINGSPATH, "-e", "--delete-rar"]
    else:
        cbr2cbzoptions = ["--configfolder", mylar.CONFIG.CT_SETTINGSPATH, "-e"]

    tagoptions = ["-s"]

    cvers = "volume="
    if mylar.CONFIG.CMTAG_VOLUME:
        if mylar.CONFIG.CMTAG_START_YEAR_AS_VOLUME:
            pass
            # comversion is already converted - just leaving this here so we know
        else:
            if mylar.CONFIG.SETDEFAULTVOLUME:
                if any([comversion is None, comversion == '', comversion == 'None']):
                    comversion = '1'
                comversion = re.sub('[^0-9]', '', comversion).strip()
            else:
                if any([comversion is None, comversion == '', comversion == 'None']):
                    comversion = None
                else:
                    comversion = re.sub('[^0-9]', '', comversion).strip()
        if comversion is not None:
            cvers = 'volume=%s' % comversion

    if readingorder is not None:
        if type(readingorder) == list:
            orderseq = []
            arcseq = []
            for osq in readingorder:
                orderseq.append(str(osq[1]))
                arcseq.append(osq[0])
            arcseqn = ','.join(arcseq).strip()
            arcseqname = re.sub(r',', '^,', arcseqn).strip()
            ordersn = ','.join(orderseq).strip()
            orders = re.sub(r',', '^,', ordersn).strip()
            rorder = 'storyArcNumber=%s, storyArc=%s' % (orders, arcseqname)
        else:
            roder = 'storyArcNumber=%s' % readingorder
    else:
        rorder = 'storyArcNumber='

    if all([agerating is not None, agerating != 'None']):
        arating = 'ageRating=%s' % (agerating)
    else:
        arating = 'ageRating='

    if local_metadata is None:
        tline = '%s, %s, %s' % (cvers, rorder, arating)
    else:
        tline = _local_metadata_line(
            local_metadata, cvers, rorder, arating
        )
    tagoptions.extend(["-m", tline])

    try:
        #from comictaggerlib import ctversion
        ct_check, ct_version = _comictagger_version(comictagger_cmd)
    except subprocess.CalledProcessError as e:
        #logger.warn(module + "[WARNING] "command '{}' return with error (code {}): {}".format(e.cmd, e.returncode, e.output))
        logger.warn(module + '[WARNING] Make sure that you are using the comictagger included with Mylar.')
        tidyup(filepath, new_filepath, new_folder, manualmeta)
        return "fail"

    logger.info('ct_check: %s' % ct_check)
    if parse_version(ct_version) >= parse_version('1.3.1'):
        if local_metadata is not None:
            use_cvapi = "False"
            tagoptions.extend(
                ["--configfolder", mylar.CONFIG.CT_SETTINGSPATH]
            )
        elif any([mylar.CONFIG.COMICVINE_API == 'None', mylar.CONFIG.COMICVINE_API is None]):
            logger.fdebug('%s ComicTagger v.%s being used - no personal ComicVine API Key supplied. Take your chances.' % (module, ct_version))
            use_cvapi = "False"
        else:
            logger.fdebug('%s ComicTagger v.%s being used - using personal ComicVine API key supplied via mylar.' % (module, ct_version))
            use_cvapi = "True"
            tagoptions.extend(["--cv-api-key", mylar.CONFIG.COMICVINE_API, "--configfolder", mylar.CONFIG.CT_SETTINGSPATH, "--notes_format", mylar.CONFIG.CT_NOTES_FORMAT])
            cv_api_url = getattr(mylar.CONFIG, "COMICVINE_URL", None)
            if cv_api_url:
                cv_api_url = cv_api_url.strip().rstrip("/")
            if not cv_api_url:
                cv_api_url = "https://comicvine.gamespot.com/api"

            tagoptions.extend(["--cv-api-url", cv_api_url])
    else:
        logger.fdebug('%s ComicTagger v.ct_version being used - personal ComicVine API key not supported in this version. Good luck.' % (module, ct_version))
        use_cvapi = "False"

    i = 1
    tagcnt = 0

    if mylar.CONFIG.CBR2CBZ_ONLY:
        logger.fdebug(module + ' CBR2CBZ Conversion only.')
    else:
        if mylar.CONFIG.CT_TAG_CR:
            tagcnt = 1
            logger.fdebug(module + ' CR Tagging enabled.')

        if mylar.CONFIG.CT_TAG_CBL:
            if not mylar.CONFIG.CT_TAG_CR: i = 2  #set the tag to start at cbl and end without doing another tagging.
            tagcnt = 2
            logger.fdebug(module + ' CBL Tagging enabled.')

    if tagcnt == 0 and not mylar.CONFIG.CBR2CBZ_ONLY:
        logger.warn(module + ' You have metatagging enabled, but you have not selected the type(s) of metadata to write. Please fix and re-run manually')
        tidyup(filepath, new_filepath, new_folder, manualmeta)
        return "fail"

    #if it's a cbz file - check if no-overwrite existing tags is enabled / disabled in config.
    if filename.endswith('.cbz'):
        if mylar.CONFIG.CT_CBZ_OVERWRITE:
            logger.fdebug(module + ' Will modify existing tag blocks even if it exists.')
        else:
            logger.fdebug(module + ' Will NOT modify existing tag blocks even if they exist already.')
            tagoptions.extend(["--nooverwrite"])

    if local_metadata is not None:
        pass
    elif issueid is None:
        tagoptions.extend(["-f", "-o"])
    else:
        tagoptions.extend(["-o", "--id", issueid])

    original_tagoptions = tagoptions
    og_tagtype = None
    # CBZ is already the desired archive format. Avoid launching ComicTagger
    # once for a guaranteed "Archive is not a RAR" result before metadata.
    initial_ctrun = _requires_archive_conversion(filename)
    error_remove = False

    while (i <= tagcnt):
        if initial_ctrun:
            f_tagoptions = cbr2cbzoptions
            f_tagoptions.extend([filepath])
        else:
            if i == 1:
                tagtype = 'cr'  # CR meta-tagging cycle.
                tagdisp = 'ComicRack tagging'
            elif i == 2:
                tagtype = 'cbl'  # Cbl meta-tagging cycle
                tagdisp = 'Comicbooklover tagging'

            f_tagoptions = original_tagoptions

            if og_tagtype is not None:
                for index, item in enumerate(f_tagoptions):
                    if item == og_tagtype:
                        f_tagoptions[index] = tagtype
            else:
                f_tagoptions.extend(["--type", tagtype, filepath])

            og_tagtype = tagtype

            logger.info(module + ' ' + tagdisp + ' meta-tagging processing started.')

        currentScriptName = [sys.executable, comictagger_cmd]
        script_cmd = currentScriptName + f_tagoptions

        if initial_ctrun:
            logger.fdebug('%s Enabling ComicTagger script with options: %s' % (module, f_tagoptions))
            script_cmdlog = script_cmd

        else:
            safe_tagoptions = list(f_tagoptions)
            if mylar.CONFIG.COMICVINE_API in safe_tagoptions:
                safe_tagoptions[
                    safe_tagoptions.index(mylar.CONFIG.COMICVINE_API)
                ] = 'REDACTED'
            logger.fdebug('%s Enabling ComicTagger script with options: %s' %(module, safe_tagoptions))
            # generate a safe command line string to execute the script and provide all the parameters
            script_cmdlog = str(currentScriptName + safe_tagoptions)

        logger.fdebug(module + ' Executing command: ' +str(script_cmdlog))
        logger.fdebug(module + ' Absolute path to script: ' +script_cmd[0])
        try:
            # use subprocess to run the command and capture output
            p = subprocess.Popen(script_cmd, stdout=subprocess.PIPE, text=True, stderr=subprocess.STDOUT)
            out, err = p.communicate()
            #logger.info(out)
            #logger.info(err)
            #if out is not None:
            #    out = out.decode('utf-8')
            if all([err is not None, err != '']):
                logger.warn('[ERROR RETURNED FROM COMIC-TAGGER] %s' % (err,))
            #    err = err.decode('utf-8')
            if initial_ctrun and 'exported successfully' in out:
                logger.fdebug('%s[COMIC-TAGGER] : %s' % (module, out))
                #Archive exported successfully to: X-Men v4 008 (2014) (Digital) (Nahga-Empire).cbz (Original deleted)
                if 'Error deleting' in filepath:
                    tf1 = out.find('exported successfully to: ')
                    tmpfilename = out[tf1 + len('exported successfully to: '):].strip()
                    error_remove = True
                else:
                    tmpfilename = re.sub('Archive exported successfully to: ', '', out.rstrip())
                if mylar.CONFIG.FILE_OPTS == 'move':
                    tmpfilename = re.sub(r'\(Original deleted\)', '', tmpfilename).strip()
                tmpf = tmpfilename
                filepath = os.path.join(comicpath, tmpf)
                if filename.lower() != tmpf.lower() and tmpf.endswith('(1).cbz'):
                    logger.fdebug('New filename [%s] is named incorrectly due to duplication during metatagging - Making sure it\'s named correctly [%s].' % (tmpf, filename))
                    tmpfilename = filename
                    filepath_new = os.path.join(comicpath, tmpfilename)
                    try:
                        os.rename(filepath, filepath_new)
                        filepath = filepath_new
                    except:
                        logger.warn('%s unable to rename file to accomodate metatagging cbz to the same filename' % module)
                if not os.path.isfile(filepath):
                    logger.fdebug('%s Trying utf-8 conversion.' % module)
                    tmpf = tmpfilename.encode('utf-8')
                    # TODO: This needs fixing to avoid it throwing errors joining string and bytes, but first we stop getting here
                    # in the first place
                    filepath = os.path.join(comicpath, tmpf)
                    if not os.path.isfile(filepath):
                        logger.fdebug('%s Trying latin-1 conversion.' % module)
                        tmpf = tmpfilename.encode('Latin-1')
                        filepath = os.path.join(comicpath, tmpf)

                logger.fdebug('%s[COMIC-TAGGER][CBR-TO-CBZ] New filename: %s' % (module, filepath))
                initial_ctrun = False
            elif initial_ctrun and 'Archive is not a RAR' in out:
                logger.fdebug('%s Output: %s' % (module,out))
                logger.warn('%s[COMIC-TAGGER] file is not in a RAR format: %s' % (module, filename))
                initial_ctrun = False
            elif initial_ctrun:
                initial_ctrun = False
                if any(['file is not expected size' in out, 'Failed the read' in out]):
                    logger.fdebug('%s Output: %s' % (module,out))
                    tidyup(og_filepath, new_filepath, new_folder, manualmeta)
                    return 'corrupt'
                else:
                    fallback_path = _fallback_rar_to_cbz(filepath)
                    if fallback_path is not None:
                        logger.info(
                            '%s[COMIC-TAGGER][CBR-TO-CBZ] Validated fallback '
                            'conversion completed: %s'
                            % (module, os.path.basename(fallback_path))
                        )
                        filepath = fallback_path
                        new_filepath = fallback_path
                        filename = os.path.basename(fallback_path)
                        os.chmod(filepath, original_perms)
                        continue
                    logger.fdebug('out: %s' % (out,))
                    logger.fdebug('filename: %s' % (filename,))
                    cbz_message = 'Failed to convert cbr to cbz - check permissions on folder %s and/or the location where Mylar is trying to tag the files from.' % mylar.CONFIG.CACHE_DIR
                    logger.warn('%s[COMIC-TAGGER][CBR-TO-CBZ]%s' % (module, cbz_message))
                    sendnotify('Error - %s' % (cbz_message), filename, module)
                    tidyup(og_filepath, new_filepath, new_folder, manualmeta)
                    return 'fail'
            elif 'Cannot find' in out:
                logger.fdebug('%s Output: %s' % (module,out))
                logger.warn('%s[COMIC-TAGGER] Unable to locate file: %s' % (module, filename))
                file_error = 'file not found||' + filename
                return file_error
            elif 'not a comic archive!' in out:
                logger.fdebug('%s Output: %s' % (module,out))
                logger.warn('%s[COMIC-TAGGER] Unable to locate file: %s' % (module, filename))
                file_error = 'file not found||%s' % filename
                return file_error
            else:
                if 'Save complete' not in out:
                    unknown_message = _sanitize_comictagger_output(out)
                    if _comicvine_rate_limited(out):
                        _start_comicvine_backoff()
                        logger.warn(
                            '%s[COMIC-TAGGER] ComicVine rate limit detected; '
                            'pausing metadata attempts for %s minutes.'
                            % (module, COMICVINE_BACKOFF_SECONDS // 60)
                        )
                    logger.warn('%s[COMIC-TAGGER][UNKNOWN-ERROR-DURING-METATAGGING] %s' % (module, unknown_message))
                    sendnotify('Error - %s' % (unknown_message), filename, module)
                    tidyup(og_filepath, new_filepath, new_folder, manualmeta)
                    return 'fail'
                else:
                    logger.info('%s[COMIC-TAGGER] Successfully wrote %s [%s]' % (module, tagdisp, filepath))
                    # ComicTagger resets the mode on save; preserve the source mode.
                    os.chmod(filepath, original_perms)
                i+=1
        except OSError as e:
            logger.warn('%s[COMIC-TAGGER] Unable to run comictagger with the options provided: %s' % (module, re.sub(f_tagoptions[f_tagoptions.index(mylar.CONFIG.COMICVINE_API)], 'REDACTED', str(script_cmd))))
            tidyup(filepath, new_filepath, new_folder, manualmeta)
            return "fail"
        except Exception as e:
            logger.warn('%s[COMIC-TAGGER] Error : %s' % (module, e))
            tidyup(filepath, new_filepath, new_folder, manualmeta)
            return "fail"
        if mylar.CONFIG.CBR2CBZ_ONLY and initial_ctrun == False:
            break

    if local_metadata is not None:
        valid, reason = validate_tagged_archive(
            filepath,
            expected_series=local_metadata.get('series'),
            expected_issue=local_metadata.get('issue'),
            expected_issue_id=local_metadata.get('comicvine_issue_id'),
        )
        if not valid:
            logger.warn(
                '%s Local metadata output failed validation: %s' % (
                    module, reason
                )
            )
            tidyup(og_filepath, new_filepath, new_folder, manualmeta)
            return 'fail'

    return filepath


def tidyup(filepath, new_filepath, new_folder, manualmeta):
   if all([new_filepath is not None, new_folder is not None]):
        if mylar.CONFIG.FILE_OPTS == 'copy' and manualmeta == False:
            if all([os.path.exists(new_folder), os.path.isfile(filepath)]):
                shutil.rmtree(new_folder)
            elif os.path.exists(new_filepath) and not os.path.exists(filepath):
                shutil.move(new_filepath, filepath + '.BAD')
        else:
            if os.path.exists(new_filepath) and not os.path.exists(filepath):
                shutil.move(new_filepath, filepath + '.BAD')
            if all([os.path.exists(new_folder), os.path.isfile(filepath)]):
                shutil.rmtree(new_folder)

def sendnotify(message, filename, module):

    prline = filename

    prline2 = 'Mylar metatagging error: ' + message + ' File: ' + prline

    try:
        if mylar.CONFIG.PROWL_ENABLED:
            pushmessage = prline
            prowl = notifiers.PROWL()
            prowl.notify(pushmessage, "Mylar metatagging error: ", module=module)

        if mylar.CONFIG.PUSHOVER_ENABLED:
            pushover = notifiers.PUSHOVER()
            pushover.notify(prline, prline2, module=module)

        if mylar.CONFIG.BOXCAR_ENABLED:
            boxcar = notifiers.BOXCAR()
            boxcar.notify(prline=prline, prline2=prline2, module=module)

        if mylar.CONFIG.PUSHBULLET_ENABLED:
            pushbullet = notifiers.PUSHBULLET()
            pushbullet.notify(prline=prline, prline2=prline2, module=module)

        if mylar.CONFIG.TELEGRAM_ENABLED:
            telegram = notifiers.TELEGRAM()
            telegram.notify(prline2)

        if mylar.CONFIG.SLACK_ENABLED:
            slack = notifiers.SLACK()
            slack.notify("Mylar metatagging error: ", prline2, module=module)

        if mylar.CONFIG.MATTERMOST_ENABLED:
            mattermost = notifiers.MATTERMOST()
            mattermost.notify("Mylar metatagging error: ", prline2, module=module)

        if mylar.CONFIG.DISCORD_ENABLED:
            discord = notifiers.DISCORD()
            discord.notify(filename, message, module=module)

        if mylar.CONFIG.EMAIL_ENABLED and mylar.CONFIG.EMAIL_ONPOST:
            logger.info("Sending email notification")
            email = notifiers.EMAIL()
            email.notify(prline2, "Mylar metatagging error: ", module=module)

        if mylar.CONFIG.GOTIFY_ENABLED:
            gotify = notifiers.GOTIFY()
            gotify.notify("Mylar metatagging error: ", prline2, module=module)
    except Exception as e:
        logger.warn('[NOTIFICATION] Unable to send notification: %s' % e)

    return
