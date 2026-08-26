# -*- coding: utf-8 -*-
# This file is part of Mylar.
#
# Mylar is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Mylar is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Mylar.  If not, see <http://www.gnu.org/licenses/>.

import re
import email.utils
import datetime
import time
from wsgiref.handlers import format_date_time

import mylar
from mylar import db, logger, filechecker, helpers, search


class search_check(object):

    def __init__(self):
        pass

    @staticmethod
    def _booktype_matches(booktype, parsed_booktype, ignore_booktype=False):
        """Treat issue-based Print and Digital series as equivalent releases."""
        return (
            all([booktype is None, parsed_booktype == 'issue'])
            or all([booktype in ('Print', 'Digital'), parsed_booktype == 'issue'])
            or all(
                [
                    booktype == 'One-Shot',
                    any(
                        [
                            parsed_booktype == 'issue',
                            'One-Shot' in parsed_booktype,
                        ]
                    ),
                ]
            )
            or all([booktype != parsed_booktype, ignore_booktype is True])
            or re.sub('None', 'issue', str(booktype)) in parsed_booktype
        )

    @staticmethod
    def _ddl_pack_volume(entry):
        """Return an explicit numeric volume from a GetComics pack title."""
        explicit_volume = entry.get('volume')
        if explicit_volume is not None and str(explicit_volume).isdigit():
            return 'v%s' % int(explicit_volume)
        match = re.search(
            r'\bvol(?:ume)?\.?\s*(\d{1,4})\b',
            str(entry.get('title', '')),
            flags=re.IGNORECASE,
        )
        if match is None:
            return None
        return 'v%s' % int(match.group(1))

    @staticmethod
    def _ddl_pack_series(entry, comic_name):
        """Match GetComics ``Vol. N`` labels to watched ``Title N`` series."""
        pack_series = entry.get('series') or entry.get('title') or entry.get('filename')
        volume = entry.get('volume')
        if not pack_series or volume is None:
            return pack_series

        def comparable(value):
            return re.sub(r'[^a-z0-9]+', '', str(value).lower())

        if comparable('%s %s' % (pack_series, volume)) == comparable(comic_name):
            return comic_name
        return pack_series

    @staticmethod
    def _ddl_pack_years_overlap(
        pack_year, issue_info, series_year=None, requested_issue=None
    ):
        """Check that a pack's advertised years overlap its watched issues."""
        advertised = [
            int(year)
            for year in re.findall(r'(?:19|20)\d{2}', str(pack_year or ''))
        ]
        if not advertised:
            return True

        if len(advertised) > 1:
            advertised_years = set(range(min(advertised), max(advertised) + 1))
        else:
            advertised_years = set(advertised)

        watched_issues = issue_info.get('issues', [])
        matched_requested = False
        if requested_issue is not None:
            requested_int = helpers.issue_number_parser(
                str(requested_issue)
            ).asInt
            requested_rows = [
                issue for issue in watched_issues
                if issue.get('int_iss') == requested_int
            ]
            if requested_rows:
                watched_issues = requested_rows
                matched_requested = True

        watched_years = set()
        for issue in watched_issues:
            for field in ('issue_date', 'release_date'):
                value = issue.get(field)
                if value and re.match(r'^(?:19|20)\d{2}', str(value)):
                    watched_years.add(int(str(value)[:4]))

        if not watched_years or advertised_years & watched_years:
            return True

        # Provider pack labels sometimes use the first on-sale year while
        # ComicVine records the adjacent cover-date year (or vice versa).
        # Permit that one-year boundary drift, but not a later volume whose
        # requested issue falls multiple years outside the archive run.
        if any(
            min(abs(year - min(advertised_years)),
                abs(year - max(advertised_years))) <= 1
            for year in watched_years
        ):
            return True

        if matched_requested:
            return False

        # Full-series packs are often labeled only with the first publication
        # year. The caller reaches this gate only after the pack's exact series
        # and requested issue range have already matched, so the tracked series
        # start year is safe evidence for later issues in the same run.
        try:
            return int(str(series_year)[:4]) in advertised_years
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _safe_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _ddl_annual_marker_matches(entry, comic_name):
        """Keep ordinary four-digit issue numbers out of annual searches.

        The legacy annual matcher treats a parsed four-digit number as a
        possible publication year for an unnumbered annual.  That is useful
        for labels such as ``Superman Annual 2013``, but it also made a normal
        issue such as ``Detective Comics #1112`` look like annual #1.  A DDL
        candidate for an explicitly named annual must advertise the annual
        itself before that compatibility rule is allowed to run.
        """
        if not re.search(r'\bannuals?\b', str(comic_name or ''), re.IGNORECASE):
            return True
        labels = ' '.join(
            str(entry.get(field) or '')
            for field in ('title', 'filename', 'series')
        )
        return bool(re.search(r'\bannuals?\b', labels, re.IGNORECASE))

    @staticmethod
    def _ignored_search_words(title, ignored_words):
        """Return configured reject terms that match the release title.

        Plain words must occupy token boundaries so an ignored term such as
        ``ebook`` does not reject a legitimate title such as ``Guidebook``.
        Punctuation-bearing patterns such as ``.exe`` remain literal matches.
        """
        title = str(title or '').lower()
        matched = []
        for ignored in ignored_words or []:
            term = str(ignored or '').strip().lower()
            if not term:
                continue
            if re.match(r'^[a-z0-9]+$', term):
                found = re.search(
                    r'(?<![a-z0-9])%s(?![a-z0-9])' % re.escape(term),
                    title,
                )
            else:
                found = term in title
            if found:
                matched.append(ignored)
        return matched

    @staticmethod
    def _ddl_dual_number_pattern():
        issue_token = r'\d+(?:\.\d+)?(?:[A-Za-z]+)?'
        return re.compile(
            r'(?<![A-Za-z0-9])#\s*(%s)\s*\(\s*#\s*(%s)\s*\)'
            % (issue_token, issue_token),
            flags=re.IGNORECASE,
        )

    @classmethod
    def _ddl_explicit_issue_numbers(cls, entry):
        """Return both numbers from an explicit GetComics dual-number label.

        Publishers sometimes continue a current series number while also
        advertising its legacy number, for example ``#14 (#800)``.  Requiring
        both hash marks and the enclosing parentheses keeps this from treating
        a release year, volume, or other parenthetical metadata as an issue.
        """
        if (
            entry.get('site') != 'DDL(GetComics)'
            or entry.get('pack') is True
        ):
            return set()

        pattern = cls._ddl_dual_number_pattern()
        numbers = set()
        for label in (entry.get('title'), entry.get('filename')):
            for match in pattern.finditer(str(label or '')):
                for value in match.groups():
                    try:
                        numbers.add(helpers.issue_number_parser(value).asInt)
                    except (AttributeError, TypeError, ValueError):
                        continue
        numbers.discard(None)
        return numbers

    @classmethod
    def _ddl_explicit_issue_matches(cls, entry, issue_number):
        if issue_number is None:
            return False
        try:
            wanted = helpers.issue_number_parser(issue_number).asInt
        except (AttributeError, TypeError, ValueError):
            return False
        return wanted in cls._ddl_explicit_issue_numbers(entry)

    @classmethod
    def _ddl_parser_title(cls, entry, issue_number):
        """Hide only the secondary number from the legacy filename parser."""
        title = str(entry.get('title') or '')
        if not cls._ddl_explicit_issue_matches(entry, issue_number):
            return title
        return cls._ddl_dual_number_pattern().sub(r'#\1', title, count=1)

    @staticmethod
    def _ddl_exact_issue_can_ignore_postdate(entry, issue_number, *issue_dates):
        """Allow a precise GetComics match to survive stale issue-date metadata.

        GetComics' post date can legitimately predate ComicVine's issue date when
        the latter is wrong.  We only relax that check when the provider title
        parses to the exact requested issue and its year agrees with at least one
        watched issue date.  The normal series, volume, and book-type checks still
        run afterwards.
        """
        if (
            entry.get('site') != 'DDL(GetComics)'
            or entry.get('pack') is True
            or issue_number is None
        ):
            return False

        try:
            parsed = filechecker.FileChecker(
                file=search_check._ddl_parser_title(entry, issue_number)
            ).listFiles()
            if parsed.get('parse_status') != 'success':
                return False
            found_issue = helpers.issue_number_parser(
                parsed.get('issue_number')
            ).asInt
            wanted_issue = helpers.issue_number_parser(issue_number).asInt
        except (AttributeError, TypeError, ValueError):
            return False

        if (
            found_issue != wanted_issue
            and not search_check._ddl_explicit_issue_matches(
                entry, issue_number
            )
        ):
            return False

        watched_years = {
            str(value)[:4]
            for value in issue_dates
            if value and re.match(r'^(?:19|20)\d{2}', str(value))
        }
        return bool(
            parsed.get('issue_year')
            and str(parsed['issue_year']) in watched_years
        )

    @staticmethod
    def _ddl_postdate_matches_other_watched_volume(
        issueid, comicname, issue_number, postdate, *target_dates
    ):
        """Detect an exact-looking release that belongs to a sibling volume.

        Providers cannot encode two identically named/year-numbered series in
        a title reliably.  When an early post date is close to another watched
        volume's same-number issue, it is evidence for that sibling rather
        than permission to bypass the target's store-date gate.
        """
        try:
            posted = datetime.datetime.strptime(
                str(postdate)[:10], '%Y-%m-%d'
            ).date()
        except (TypeError, ValueError):
            return False
        parsed_targets = []
        for value in target_dates:
            try:
                if value not in (None, '', '0000-00-00'):
                    parsed_targets.append(datetime.datetime.strptime(
                        str(value)[:10], '%Y-%m-%d'
                    ).date())
            except (TypeError, ValueError):
                continue
        if not parsed_targets or min(parsed_targets) - posted < datetime.timedelta(days=21):
            return False

        try:
            rows = db.DBConnection().select(
                'SELECT I.IssueID,I.ReleaseDate,I.IssueDate,I.DigitalDate '
                'FROM issues AS I JOIN comics AS C ON C.ComicID=I.ComicID '
                'WHERE C.ComicName=? AND I.Issue_Number=? AND I.IssueID<>? '
                'AND NOT I.Deleted',
                [str(comicname), str(issue_number), str(issueid)],
            ) or []
        except Exception:
            return False
        for row in rows:
            for field in ('ReleaseDate', 'IssueDate', 'DigitalDate'):
                try:
                    sibling = datetime.datetime.strptime(
                        str(row[field])[:10], '%Y-%m-%d'
                    ).date()
                except (KeyError, TypeError, ValueError):
                    continue
                if abs((sibling - posted).days) <= 7:
                    return True
        return False

    def _process_entry(self, entry, is_info):
        if is_info:
            ComicName = is_info['ComicName']
            nzbprov = is_info['nzbprov']
            RSS = is_info['RSS']
            UseFuzzy = is_info['UseFuzzy']
            StoreDate = is_info['StoreDate']
            IssueDate = is_info['IssueDate']
            digitaldate = is_info['digitaldate']
            booktype = is_info['booktype']
            ignore_booktype = is_info['ignore_booktype']
            SeriesYear = is_info['SeriesYear']
            ComicVersion = is_info['ComicVersion']
            IssDateFix = is_info['IssDateFix']
            ComicYear = comyear = is_info['ComicYear']
            IssueID = is_info['IssueID']
            ComicID = is_info['ComicID']
            IssueNumber = is_info['IssueNumber']
            requested_issue_number = is_info.get('requested_issue_number')
            if requested_issue_number not in (None, 'None'):
                # The one-shot search loop may deliberately remove #0/#1 from
                # the provider query.  Verification must still compare the
                # candidate against the real watched issue number.
                IssueNumber = requested_issue_number
            manual = is_info['manual']
            newznab_host = is_info['newznab_host']
            torznab_host = is_info['torznab_host']
            oneoff = is_info['oneoff']
            tmpprov = is_info['tmpprov']
            SARC = is_info['SARC']
            IssueArcID = is_info['IssueArcID']
            cmloopit = is_info['cmloopit']
            findcomiciss = is_info['findcomiciss']
            intIss = is_info['intIss']
            if intIss is None and requested_issue_number not in (None, 'None'):
                intIss = helpers.issue_number_parser(
                    requested_issue_number
                ).asInt
                findcomiciss = str(requested_issue_number)
            chktpb = is_info['chktpb']
            provider_stat = is_info['provider_stat']

        try:
            pack = entry['pack']
        except Exception:
            pack = False

        if (
            pack is True
            and entry.get('site') == 'DDL(GetComics)'
            and not is_info.get('allow_packs', False)
        ):
            logger.fdebug(
                '[DDL-PACKS] Automatic GetComics pack downloads are disabled. '
                'Ignoring %s.' % entry.get('filename', entry.get('title'))
            )
            return None

        if (
            entry.get('site') == 'DDL(GetComics)'
            and not self._ddl_annual_marker_matches(entry, ComicName)
        ):
            logger.fdebug(
                '[DDL-ANNUAL-SAFETY] Refusing ordinary-series candidate for '
                'annual search %s: %s',
                ComicName,
                entry.get('title', entry.get('filename')),
            )
            return None

        if pack is True and entry.get('site') == 'DDL(GetComics)':
            edition_label = ' '.join(
                str(entry.get(field) or '')
                for field in ('title', 'filename', 'series')
            )
            if re.search(r'\bpanini\b', edition_label, re.IGNORECASE):
                logger.warn(
                    '[DDL-PACK-SAFETY] Refusing Panini collected edition: %s'
                    % entry.get('filename', entry.get('title'))
                )
                return None

        alt_match = False
        #logger.fdebug('entry: %s' % (entry,))

        logger.fdebug("checking search result: %s" % entry['title'])
        # some nzbsites feel that comics don't deserve a nice regex to strip
        # the crap from the header, the end result is that we're dealing with
        # the actual raw header which causes incorrect matches below. This is a
        # temporary cut from the experimental search option (findcomicfeed) as
        # it does this part well usually.
        except_list = [
            'releases',
            'gold line',
            'distribution',
            '0-day',
            '0 day',
        ]
        splitTitle = entry['title'].split("\"")
        _digits = re.compile(r'\d')

        ComicTitle = entry['title']
        for subs in splitTitle:
            logger.fdebug('sub: %s' % subs)
            try:
                if (
                    len(subs) >= len(ComicName)
                    and not any(d in subs.lower() for d in except_list)
                    and bool(_digits.search(subs)) is True
                ):
                    if subs.lower().startswith('for'):
                        if ComicName.lower().startswith('for'):
                            pass
                        else:
                            # this is the crap we ignore. Continue
                            continue
                        logger.fdebug(
                            'Detected crap within header. Ignoring this portion'
                            ' of the result in order to see if it\'s a valid'
                            ' match.'
                        )
                    ComicTitle = subs
                    break
            except Exception:
                break

        ignored = self._ignored_search_words(
            ComicTitle, mylar.CONFIG.IGNORE_SEARCH_WORDS
        )

        if ignored:
            logger.fdebug('[IGNORE_SEARCH_WORDS] %s exists within the search result (%s). Ignoring this result.' % (ignored, ComicTitle))
            return None

        comsize_m = 0
        if nzbprov != "dognzb":
            # rss for experimental doesn't have the size constraints embedded.
            # So we do it here.
            if RSS == "yes":
                comsize_b = entry['length']
            else:
                # Experimental already has size constraints done.
                if nzbprov == 'experimental':
                    # we only want the size from the rss as
                    # the search/api has it already.
                    comsize_b = entry['length']
                else:
                    try:
                        if entry['site'] == 'DDL(GetComics)':
                            comsize_b = entry['size']
                            if comsize_b is not None:
                                cb2 = re.sub(r'[^0-9]', '', comsize_b).strip()
                                if cb2 == '' or int(cb2) == 0:
                                    logger.fdebug(
                                        'Unknown filesize encountered. Ignoring '
                                        'optional size limits.'
                                    )
                                    comsize_b = None
                                else:
                                    comsize_b = helpers.human2bytes(entry['size'])
                        elif entry['site'] == 'DDL(External)':
                            comsize_b = '0' #External links ! filesize
                        elif entry['site'] == 'AirDCPP':
                            # Use size_bytes if available, otherwise use the formatted size string
                            if 'size_bytes' in entry and entry['size_bytes']:
                                comsize_b = entry['size_bytes']
                            else:
                                comsize_b = helpers.human2bytes(entry['size'])
                    except (
                        AttributeError,
                        AssertionError,
                        IndexError,
                        KeyError,
                        TypeError,
                        ValueError,
                    ) as err:
                        # feedparser entries expose ``enclosures`` as an
                        # attribute, while GetComics/API entries are plain
                        # dictionaries.  A missing or unusual size is not a
                        # reason to discard an otherwise valid release: size
                        # limits are explicitly skipped below when the value
                        # cannot be determined.
                        enclosures = getattr(entry, 'enclosures', None)
                        if enclosures is None and isinstance(entry, dict):
                            enclosures = entry.get('enclosures')
                        try:
                            comsize_b = enclosures[0]['length']
                        except (IndexError, KeyError, TypeError):
                            logger.warn(
                                '[SEARCH-PARSER] Unable to determine the size '
                                'for %s (%s). Continuing without a size check.'
                                % (entry.get('title', entry), err)
                            )
                            comsize_b = None

            logger.fdebug('comsize_b: %s' % comsize_b)
            # file restriction limitation here
            # Experimental (has it embeded in search and rss checks)

            if comsize_b is None or comsize_b == '0':
                logger.fdebug(
                    'Size of file cannot be retrieved.'
                    ' Ignoring size-comparison and continuing.'
                )
                # comsize_b = 0
            else:
                if entry['title'][:17] != '0-Day Comics Pack':
                    comsize_m = helpers.human_size(comsize_b)
                    logger.fdebug('size given as: %s' % comsize_m)
                    # ----size constraints.
                    # if it's not within size constaints - dump it now.
                    if mylar.CONFIG.USE_MINSIZE:
                        conv_minsize = helpers.human2bytes(
                            mylar.CONFIG.MINSIZE + "M"
                        )
                        logger.fdebug(
                            'comparing Min threshold %s .. to .. nzb %s'
                            % (conv_minsize, comsize_b)
                        )
                        if int(conv_minsize) > int(comsize_b):
                            logger.fdebug(
                                'Failure to meet the Minimum size threshold'
                                ' - skipping'
                            )
                            return None
                    if mylar.CONFIG.USE_MAXSIZE:
                        conv_maxsize = helpers.human2bytes(
                            mylar.CONFIG.MAXSIZE + "M"
                        )
                        logger.fdebug(
                            'comparing Max threshold %s .. to .. nzb %s'
                            % (conv_maxsize, comsize_b)
                        )
                        if int(comsize_b) > int(conv_maxsize):
                            logger.fdebug(
                                'Failure to meet the Maximium size threshold'
                                ' - skipping'
                            )
                            return None

        if mylar.CONFIG.IGNORE_COVERS is True:
            cvrchk = re.sub(r'[\s\s+\_\.]', '', entry['title']).lower()
            if any(['coversonly' in cvrchk, 'coveronly' in cvrchk]):
                logger.fdebug('Cover(s) only detected. Ignoring result.')
                return None

        # A provider collection title can look like an ordinary issue when its
        # volume number equals the requested issue number (for example,
        # ``Wonder Woman Vol. 3 ... (TPB)`` while searching for issue #3).
        # Fuzzy book-type matching must never turn an explicitly collected
        # release into a standard issue candidate.
        collected_marker = re.search(
            r'(?i)(?:\((?:tpb|hc|gn)\)|\btrade paperback\b|\bhardcover\b|'
            r'\bgraphic novel\b|\bomnibus\b|\bcomplete collection\b)',
            '%s %s' % (entry.get('title', ''), entry.get('filename', '')),
        )
        if (
            'DDL' in nzbprov
            and booktype not in ('TPB', 'HC', 'GN')
            and collected_marker
            and not (
                pack is True
                and is_info.get('allow_packs', False)
            )
        ):
            logger.info(
                '[DDL-IDENTITY] Refusing explicitly collected release for '
                'standard issue %s: %s',
                IssueNumber,
                entry.get('title'),
            )
            return None

        # ---- date constaints.
        # if the posting date is prior to the publication date,
        # dump it and save the time.
        # logger.fdebug('entry: %s' % entry)
        if nzbprov == 'experimental':
            pubdate = entry['pubdate']
        else:
            try:
                pubdate = entry['updated']
            except Exception:
                try:
                    pubdate = entry['pubdate']
                except Exception as e:
                    logger.fdebug(
                        'Invalid date found. Unable to continue'
                        ' - skipping result. Error returned: %s' % e
                    )
                    return None

        if UseFuzzy == "1" or nzbprov.lower() == 'airdcpp':
            logger.fdebug(
                'Year has been fuzzied for this series, or provider is AirDC++'
                ' ignoring store date comparison entirely.'
            )
            postdate_int = None
            issuedate_int = None
        else:
            # use store date instead of publication date for comparisons since
            # publication date is usually +2 months
            if StoreDate is None or StoreDate == '0000-00-00':
                if IssueDate is None or IssueDate == '0000-00-00':
                    logger.fdebug(
                        'Invalid store date & issue date detected - you'
                        ' probably should refresh the series or wait for CV'
                        ' to correct the data'
                    )
                    return None
                else:
                    stdate = IssueDate
                logger.fdebug('issue date used is : %s' % stdate)
            else:
                stdate = StoreDate
                logger.fdebug('store date used is : %s' % stdate)
            logger.fdebug('date used is : %s' % stdate)

            postdate_int = None
            if all(['DDL' in nzbprov, len(pubdate) == 10]):
                postdate_int = pubdate
                logger.fdebug(
                    '[%s] postdate_int (%s): %s'
                    % (nzbprov, type(postdate_int), postdate_int)
                )
            if any(
                [postdate_int is None, type(postdate_int) != int]
            ) or not RSS == 'no':
                # convert it to a tuple
                dateconv = email.utils.parsedate_tz(pubdate)

                try:
                    dateconv2 = datetime.datetime(*dateconv[:6])
                except TypeError as e:
                    logger.warn(
                        'Unable to convert timestamp from : %s [%s]'
                        % ((dateconv,), e)
                    )
                try:
                    # convert it to a numeric time, then subtract the
                    # timezone difference (+/- GMT)
                    if dateconv[-1] is not None:
                        postdate_int = (
                            time.mktime(dateconv[: len(dateconv) - 1])
                            - dateconv[-1]
                        )
                    else:
                        postdate_int = time.mktime(
                            dateconv[: len(dateconv) - 1]
                        )
                except Exception as e:
                    logger.warn(
                        'Unable to parse posting date from provider result set'
                        ' for : %s. Error returned: %s' % (entry['title'], e)
                    )
                    return None

            if all([digitaldate != '0000-00-00', digitaldate is not None]):
                i = 0
            else:
                digitaldate_int = '00000000'
                i = 1

            while i <= 1:
                if i == 0:
                    usedate = digitaldate
                else:
                    usedate = stdate
                logger.fdebug('usedate: %s' % usedate)
                # convert it to a Thu, 06 Feb 2014 00:00:00 format
                issue_converted = datetime.datetime.strptime(
                    usedate.rstrip(), '%Y-%m-%d'
                )
                issue_convert = issue_converted + datetime.timedelta(days=-1)
                # to get past different locale's os-dependent dates, let's
                # convert it to a generic datetime format
                try:
                    stamp = time.mktime(issue_convert.timetuple())
                    issconv = format_date_time(stamp)
                except OverflowError as e:
                    logger.fdebug(
                        'Error converting the timestamp into a generic format:'
                        ' %s' % e
                    )
                    issconv = issue_convert.strftime('%a, %d %b %Y %H:%M:%S')
                # convert it to a tuple
                econv = email.utils.parsedate_tz(issconv)
                econv2 = datetime.datetime(*econv[:6])
                # convert it to a numeric and drop the GMT/Timezone
                try:
                    usedate_int = time.mktime(econv[: len(econv) - 1])
                except OverflowError:
                    logger.fdebug(
                        'Unable to convert timestamp to integer format.'
                        ' Forcing things through.'
                    )
                    isyear = econv[1]
                    epochyr = '1970'
                    if int(isyear) <= int(epochyr):
                        tm = datetime.datetime(1970, 1, 1)
                        try:
                            usedate_int = int(time.mktime(tm.timetuple()))
                        except Exception as e:
                            logger.warn(
                                '[%s] Failed to convert tm of [%s]' % (e,tm)
                            )
                            logger.fdebug('issconv: %s' % issconv)
                            diff = issue_convert - tm
                            logger.fdebug('diff: %s' % diff)
                            usedate_int = diff.total_seconds()
                    else:
                        continue
                if i == 0:
                    digitaldate_int = usedate_int
                    digconv2 = econv2
                else:
                    issuedate_int = usedate_int
                    issconv2 = econv2
                i += 1

            try:
                # try new method to get around issues populating in a diff
                # timezone thereby putting them in a different day.
                # logger.info('digitaldate: %s' % digitaldate)
                # logger.info('dateconv2: %s' % dateconv2.date())
                # logger.info('digconv2: %s' % digconv2.date())
                if (
                    digitaldate != '0000-00-00'
                    and dateconv2.date() >= digconv2.date()
                ):
                    logger.fdebug(
                        '%s is after DIGITAL store date of %s'
                        % (pubdate, digitaldate)
                    )
                elif dateconv2.date() < issconv2.date() and (
                    not self._ddl_exact_issue_can_ignore_postdate(
                        entry, IssueNumber, IssueDate, StoreDate, digitaldate
                    )
                    or self._ddl_postdate_matches_other_watched_volume(
                        IssueID,
                        ComicName,
                        IssueNumber,
                        pubdate,
                        IssueDate,
                        StoreDate,
                        digitaldate,
                    )
                ):
                    logger.fdebug(
                        '[CONV] pubdate: %s  < storedate: %s'
                        % (dateconv2.date(), issconv2.date())
                    )
                    logger.fdebug(
                        '%s is before store date of %s. Ignoring search result'
                        ' as this is not the right issue.'
                        % (pubdate, stdate)
                    )
                    return None
                else:
                    logger.fdebug(
                        '[CONV] %s is after store date of %s'
                        % (pubdate, stdate)
                    )
            except Exception as e:
                # if the above fails, drop down to the integer compare method
                # as a failsafe.
                if digitaldate is not None and all(
                    [
                        digitaldate != '0000-00-00',
                        postdate_int >= digitaldate_int
                    ]
                ):
                    logger.fdebug(
                        '%s is after DIGITAL store date of %s'
                        % (pubdate, digitaldate)
                    )
                elif postdate_int < issuedate_int and (
                    not self._ddl_exact_issue_can_ignore_postdate(
                        entry, IssueNumber, IssueDate, StoreDate, digitaldate
                    )
                    or self._ddl_postdate_matches_other_watched_volume(
                        IssueID,
                        ComicName,
                        IssueNumber,
                        pubdate,
                        IssueDate,
                        StoreDate,
                        digitaldate,
                    )
                ):
                    logger.fdebug(
                        '[INT]pubdate: %s  < storedate: %s'
                        % (postdate_int, issuedate_int)
                    )
                    logger.fdebug(
                        '%s is before store date of %s. Ignoring search result'
                        ' as this is not the right issue.'
                        % (pubdate, stdate)
                    )
                    return None
                else:
                    logger.fdebug(
                        '[INT] %s is after store date of %s' % (pubdate, stdate)
                    )
        # -- end size constaints.
        if '(digital first)' in ComicTitle.lower():
            dig_moving = re.sub(
                r'\(digital first\)', '', ComicTitle.lower()
            ).strip()
            dig_moving = re.sub(r'[\s+]', ' ', dig_moving)
            dig_mov_end = '%s (Digital First)' % dig_moving
            thisentry = dig_mov_end
        else:
            thisentry = ComicTitle

        logger.fdebug('Entry: %s' % thisentry)
        cleantitle = thisentry

        if 'mixed format' in cleantitle.lower():
            cleantitle = re.sub('mixed format', '', cleantitle).strip()
            logger.fdebug(
                'removed extra information after issue # that'
                ' is not necessary: %s' % cleantitle
            )
        exact_collected = all(
            [
                entry.get('exact_collected') is True,
                entry.get('site') == 'DDL(GetComics)',
                entry.get('gc_booktype') in ('GN', 'HC', 'TPB'),
                entry.get('gc_booktype') == booktype,
            ]
        )

        # Canonical one-volume works have already passed exact provider URL,
        # title, format, and year checks.  Represent the watched issue
        # explicitly instead of asking the normal issue filename parser to
        # infer a number that the release intentionally does not contain.
        if exact_collected:
            ffc = filechecker.FileChecker()
            dnr = ffc.dynamic_replace(ComicName)
            parsed_comic = {
                'booktype': entry['gc_booktype'],
                'comicfilename': entry['filename'],
                'series_name': ComicName,
                'series_name_decoded': ComicName,
                'issueid': None,
                'dynamic_name': dnr['mod_seriesname'],
                'issues': None,
                'series_volume': None,
                'alt_series': None,
                'alt_issue': None,
                'issue_year': entry['year'],
                'issue_number': str(IssueNumber),
                'scangroup': None,
                'reading_order': None,
                'sub': None,
                'comiclocation': None,
                'parse_status': 'success',
            }
        # only send it to parser if it's not a DDL + pack (already parsed)
        elif pack is True and 'DDL' in entry['site']:
            logger.fdebug('parsing pack...')
            ffc = filechecker.FileChecker()
            pack_series = self._ddl_pack_series(entry, ComicName)
            if not pack_series:
                logger.warn('[DDL-PARSER] Ignoring pack result without a series or title.')
                return None
            dnr = ffc.dynamic_replace(pack_series)
            parsed_comic = {'booktype': entry['gc_booktype'],
                            'comicfilename': entry['filename'],
                            'series_name': pack_series,
                            'series_name_decoded': pack_series,
                            'issueid': None,
                            'dynamic_name': dnr['mod_seriesname'],
                            'issues': entry['issues'],
                            'series_volume': self._ddl_pack_volume(entry),
                            'alt_series': None,
                            'alt_issue': None,
                            'issue_year': entry['year'],
                            'issue_number': None,
                            'scangroup': None,
                            'reading_order': None,
                            'sub': None,
                            'comiclocation': None,
                            'parse_status': 'success'}


        # send it to the parser here.
        else:
            parser_title = self._ddl_parser_title(entry, IssueNumber)
            p_comic = filechecker.FileChecker(
                file=parser_title, watchcomic=ComicName
            )
            parsed_comic = p_comic.listFiles()

        logger.fdebug('parsed_info: %s' % parsed_comic)
        logger.fdebug(
            'booktype: %s / parsed_booktype: %s [ignore_booktype: %s]'
            % (booktype, parsed_comic['booktype'], ignore_booktype)
        )
        if parsed_comic['parse_status'] == 'success' and self._booktype_matches(
            booktype, parsed_comic['booktype'], ignore_booktype
        ):
            try:
                fcomic = filechecker.FileChecker(watchcomic=ComicName)
                filecomic = fcomic.matchIT(parsed_comic)
            except Exception as e:
                logger.error('[PARSE-ERROR]: %s' % e)
                return None
            else:
                logger.fdebug('match_check: %s' % filecomic)
                if exact_collected and filecomic['process_status'] == 'match':
                    filecomic['justthedigits'] = str(IssueNumber)
                    filecomic['booktype'] = entry['gc_booktype']
                elif (
                    filecomic['process_status'] == 'match'
                    and self._ddl_explicit_issue_matches(entry, IssueNumber)
                ):
                    logger.info(
                        '[DDL-DUAL-NUMBER] Accepting explicit dual-number '
                        'release %s for watched issue %s.'
                        % (entry.get('title'), IssueNumber)
                    )
                    filecomic['justthedigits'] = str(IssueNumber)
                if filecomic['process_status'] == 'fail':
                    logger.fdebug(
                        '%s was not a match to %s (%s)'
                        % (cleantitle, ComicName, SeriesYear)
                    )
                    return None
                elif filecomic['process_status'] == 'alt_match':
                    # if it's an alternate series match, we'll retain each value
                    # until the search has compeletely run, compiling matches.
                    # If at any point it's a standard match (ie. non-alternate
                    # series) that will be accepted as the one match and
                    # ignore the alts. Once all the search options have been
                    # exhausted and no matches aside from alternate series then
                    # we go get the best result from that list
                    logger.fdebug(
                        '%s was a match due to alternate matching.  Continuing'
                        ' to search, but retaining this result just in case.'
                        % ComicTitle
                    )
                    alt_match = True
        elif booktype != parsed_comic['booktype'] and ignore_booktype is False:
            logger.fdebug(
                'Booktypes do not match. Looking for %s, this is a %s.'
                ' Ignoring this result.' % (booktype, parsed_comic['booktype'])
            )
            return None
        else:
            logger.fdebug(
                'Unable to parse name properly: %s. Ignoring this result'
                % parsed_comic
            )
            return None

        # adjust for covers only by removing them entirely...
        vers4year = "no"
        vers4vol = "no"
        versionfound = "no"

        if ComicVersion:
            ComVersChk = re.sub("[^0-9]", "", ComicVersion)
            if ComVersChk == '' or ComVersChk == '1':
                ComVersChk = 0
        else:
            ComVersChk = 0

        fndcomicversion = None

        if parsed_comic['series_volume'] is not None:
            versionfound = "yes"
            if len(parsed_comic['series_volume'][1:]) == 4 and (
                parsed_comic['series_volume'][1:].isdigit()
            ):  # v2013
                logger.fdebug(
                    "[Vxxxx] Version detected as %s"
                    % (parsed_comic['series_volume'])
                )
                vers4year = "yes"
                fndcomicversion = parsed_comic['series_volume']
            elif len(parsed_comic['series_volume'][1:]) == 1 and (
                parsed_comic['series_volume'][1:].isdigit()
            ):  # v2
                logger.fdebug(
                    "[Vx] Version detected as %s"
                    % parsed_comic['series_volume']
                )
                vers4vol = parsed_comic['series_volume']
                fndcomicversion = parsed_comic['series_volume']
            elif (
                parsed_comic['series_volume'][1:].isdigit()
                and len(parsed_comic['series_volume']) < 4
            ):
                logger.fdebug(
                    '[Vxxx] Version detected as %s'
                    % parsed_comic['series_volume']
                )
                vers4vol = parsed_comic['series_volume']
                fndcomicversion = parsed_comic['series_volume']
            elif (
                parsed_comic['series_volume'].isdigit()
                and len(parsed_comic['series_volume']) <= 4
            ):
                # this stuff is necessary for 32P volume manipulation
                if len(parsed_comic['series_volume']) == 4:
                    vers4year = "yes"
                    fndcomicversion = parsed_comic['series_volume']
                elif len(parsed_comic['series_volume']) == 1:
                    vers4vol = parsed_comic['series_volume']
                    fndcomicversion = parsed_comic['series_volume']
                elif len(parsed_comic['series_volume']) < 4:
                    vers4vol = parsed_comic['series_volume']
                    fndcomicversion = parsed_comic['series_volume']
                else:
                    logger.fdebug(
                        "error - unknown length for : %s"
                        % parsed_comic['series_volume']
                    )

        yearmatch = False
        #logger.fdebug('UseFuzzy: %s / ComVersChk: %s / IssDateFix: %s' % (UseFuzzy, ComVersChk, IssDateFix))
        if vers4vol != "no" or vers4year != "no":
            logger.fdebug(
                'Series Year not provided but Series Volume detected of %s.'
                ' Bypassing Year Match.'
                % fndcomicversion
            )
            yearmatch = True
        elif ComVersChk == 0 and parsed_comic['issue_year'] is None:
            logger.fdebug(
                'Series version detected as V1 (only series in existance with'
                ' that title). Bypassing Year/Volume check'
            )
            yearmatch = True
        elif (
            any(
                [
                    UseFuzzy == "0",
                    UseFuzzy == "2",
                    UseFuzzy is None,
                    IssDateFix != "no",
                ]
            )
            and parsed_comic['issue_year'] is not None
        ):
            if any(
                [
                    parsed_comic['issue_year'][:-2] == '19',
                    parsed_comic['issue_year'][:-2] == '20',
                ]
            ):
                if str(comyear) == parsed_comic['issue_year']:
                    logger.fdebug('%s - right years match baby!' % comyear)
                    yearmatch = True
                else:
                    logger.fdebug(
                        '%s - not right - years do not match' % comyear
                    )
                    yearmatch = False
                    if UseFuzzy == "2":
                        # Fuzzy the year +1 and -1
                        ComUp = int(ComicYear) + 1
                        ComDwn = int(ComicYear) - 1
                        if (
                            str(ComUp) in parsed_comic['issue_year']
                            or str(ComDwn) in parsed_comic['issue_year']
                        ):
                            logger.fdebug(
                                'Fuzzy Logicd the Year and matched to a year'
                                ' of %s' % parsed_comic['issue_year']
                            )
                            yearmatch = True
                        else:
                            logger.fdebug(
                                '%s Fuzzy logicd the Year and year still did'
                                ' not match.' % comyear
                            )
                    # let's do this here and save a few extra loops ;)
                    # fix for issue dates between Nov-Dec/Jan
                    if IssDateFix != "no" and UseFuzzy != "2":
                        if (
                            IssDateFix == "01"
                            or IssDateFix == "02"
                            or IssDateFix == "03"
                        ):
                            ComicYearFix = int(ComicYear) - 1
                            if str(ComicYearFix) in parsed_comic['issue_year']:
                                logger.fdebug(
                                    'Further analysis reveals this was'
                                    ' published inbetween Nov-Jan, decreasing'
                                    ' year to %s has resulted in a match!'
                                    % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug(
                                    '%s- not the right year.' % comyear
                                )
                        else:
                            ComicYearFix = int(ComicYear) + 1
                            if str(ComicYearFix) in parsed_comic['issue_year']:
                                logger.fdebug(
                                    'Further analysis reveals this was'
                                    ' published inbetween Nov-Jan, incrementing'
                                    ' year to %s has resulted in a match!'
                                    % ComicYearFix
                                )
                                yearmatch = True
                            else:
                                logger.fdebug(
                                    '%s - not the right year.' % comyear
                                )
        elif UseFuzzy == "1":
            yearmatch = True

        if yearmatch is False and pack is False:
            if self._ddl_exact_issue_can_ignore_postdate(
                entry, IssueNumber, IssueDate, StoreDate, digitaldate
            ):
                logger.info(
                    '[DDL-DATE-METADATA] Accepting exact issue %s using a '
                    'matching watched release year despite stale issue-year '
                    'metadata.' % IssueNumber
                )
                yearmatch = True
            else:
                return None

        annualize = False
        if 'annual' in ComicName.lower():
            logger.fdebug(
                "IssueID of : %s This is an annual...let's adjust." % IssueID
            )
            annualize = True

        D_ComicVersion = 1
        F_ComicVersion = None

        if versionfound == "yes" or annualize is True:
            logger.fdebug("volume detection commencing - adjusting length.")
            logger.fdebug("watch comicversion is %s" % ComicVersion)
            logger.fdebug("version found: %s" % fndcomicversion)
            logger.fdebug("vers4year: %s" % vers4year)
            logger.fdebug("vers4vol: %s" % vers4vol)

            if vers4year != "no" or vers4vol != "no":
                # if the volume is None, assume it's a V1 to increase % hits
                if ComVersChk == 0:
                    D_ComicVersion = 1
                else:
                    D_ComicVersion = ComVersChk

            # if this is a one-off, SeriesYear will be None and cause errors.
            S_ComicVersion = 0
            if all([SeriesYear is not None, annualize is False]):
                S_ComicVersion = str(SeriesYear)

            if fndcomicversion:
                F_ComicVersion = re.sub("[^0-9]", "", fndcomicversion)
                # if found volume is a vol.0, up it to vol.1 (since there is no V0)
                if F_ComicVersion == '0':
                    if annualize is True:
                        F_ComicVersion = parsed_comic['issue_year']
                    else:
                        # need to convert dates to just be yyyy-mm-dd and do comparison,
                        # time operator in the below calc
                        F_ComicVersion = '1'
            else:
                F_ComicVersion = '1'

            logger.fdebug('FCVersion: %s' % F_ComicVersion)
            logger.fdebug('DCVersion: %s' % D_ComicVersion)
            logger.fdebug('SCVersion: %s' % S_ComicVersion)
            logger.fdebug('ComicYear: %s' % ComicYear)

            # here's the catch, sometimes annuals get posted as the Pub Year
            # instead of the Series they belong to (V2012 vs V2013)
            annual_issue_number = self._safe_int(parsed_comic['issue_number'])
            if all(
                    [
                        annualize is True,
                        annual_issue_number is not None,
                    ]
            ) and any(
                    [
                        int(ComicYear) == int(F_ComicVersion),
                        int(ComicYear) == annual_issue_number,
                    ]
            ):
                logger.fdebug(
                    "We matched on versions for annuals %s (%s = %s = %s)"
                    % (ComicYear, fndcomicversion, F_ComicVersion, parsed_comic['issue_number'])
                )
            elif all(
                    [
                         booktype != 'TPB',
                         booktype != 'HC',
                         booktype != 'GN',
                         booktype != 'TPB/GN/HC/One-Shot',
                    ]
                ) and (
                    int(F_ComicVersion) == int(D_ComicVersion)
                    or int(F_ComicVersion) == int(S_ComicVersion)
            ):
                logger.fdebug("We matched on versions...%s" % fndcomicversion)
            elif all(
                    [
                        'DDL' in nzbprov,
                        pack is True,
                        ComVersChk == 0,
                    ]
            ):
                # ComicVine frequently leaves ComicVersion empty for rebooted
                # series while GetComics accurately labels the pack as Vol. 2
                # or later.  Pack issue IDs and advertised-year overlap are
                # validated below, and download-range safety is enforced again
                # before queueing, so a missing watched volume should not make
                # the correct archive undiscoverable.
                logger.info(
                    '[DDL-PACKS] Accepting provider volume %s because the '
                    'watched series has no explicit volume metadata.'
                    % F_ComicVersion
                )
            else:
                if any(
                       [
                           booktype == 'TPB',
                           booktype == 'HC',
                           booktype == 'GN',
                           booktype == 'TPB/GN/HC/One-Shot',
                       ]
                    ) and any([
                       all(
                       [
                           int(F_ComicVersion) == int(findcomiciss)
                           and filecomic['justthedigits'] is None
                       ]
                    ), all(
                       [
                           int(F_ComicVersion) == int(findcomiciss)
                           and ComicYear == parsed_comic['issue_year']
                       ]
                    )
                ]):
                    logger.fdebug(
                        '%s detected - reassigning volume %s to match as the'
                        ' issue number based on Volume'
                        % (booktype, fndcomicversion)
                    )
                elif all(
                         [
                             booktype == 'TPB',
                             booktype == 'HC',
                             booktype == 'GN',
                             booktype == 'TPB/GN/HC/One-Shot',
                         ]
                    ) and all(
                    [
                        int(F_ComicVersion) == int(findcomiciss),
                        fndcomicversion is not None,
                        booktype in filecomic['booktype'],
                        filecomic['justthedigits'] is None,
                    ]
                ):
                    logger.fdebug(
                        '%s detected - reassigning volume %s to match as the issue number'
                        % (booktype, fndcomicversion)
                    )
                else:
                    logger.fdebug("Versions wrong. Ignoring possible match.")
                    return None

        downloadit = False

        if all(['DDL' in nzbprov, pack is True]):
            logger.fdebug(
                '[PACK-QUEUE] %s Pack detected for %s.'
                % (nzbprov, entry['filename'])
            )

            # find the pack range.
            pack_issuelist = None
            issueid_info = None
            try:
                if not entry['title'].startswith('0-Day Comics Pack'):
                    pack_issuelist = entry['issues']
                    if (is_info or {}).get('upgrade'):
                        issueid_info = helpers.issue_find_ids(
                            ComicName, ComicID, pack_issuelist, IssueNumber,
                            entry['id'],
                            include_downloaded_issueid=IssueID,
                        )
                    else:
                        issueid_info = helpers.issue_find_ids(
                            ComicName, ComicID, pack_issuelist, IssueNumber,
                            entry['id'],
                        )
                    if issueid_info['valid'] is True:
                        logger.info(
                            'Issue Number %s exists within pack. Continuing.'
                            % IssueNumber
                        )
                        if not self._ddl_pack_years_overlap(
                            entry.get('year'),
                            issueid_info,
                            SeriesYear,
                            requested_issue=IssueNumber,
                        ):
                            logger.warn(
                                '[DDL-PACKS] Pack years %s do not overlap the '
                                'watched issue dates. Ignoring %s.'
                                % (entry.get('year'), entry.get('filename'))
                            )
                            return None
                    elif (
                        entry.get('site') == 'DDL(GetComics)'
                        and re.search(r'[¼½¾]', str(IssueNumber or ''))
                    ):
                        # Fractional issues are often present in a provider's
                        # first split archive without being advertised by its
                        # whole-number range.  Let GetComics inspect the remote
                        # ZIP index, but scope the candidate to only this issue;
                        # parse_downloadresults still fails closed unless one
                        # exact series/year/member is proven.
                        issueid_info = {
                            'valid': True,
                            'exact_member_required': True,
                            'issue_range': issueid_info.get('issue_range', []),
                            'issues': [{
                                'issueid': IssueID,
                                'int_iss': helpers.issue_number_parser(
                                    IssueNumber
                                ).asInt,
                                'issuenumber': IssueNumber,
                                'issue_date': IssueDate,
                                'release_date': StoreDate,
                            }],
                        }
                        logger.info(
                            '[DDL-REMOTE-ZIP] Fractional issue %s is not in the '
                            'advertised integer range; requiring one exact '
                            'remote archive member.',
                            IssueNumber,
                        )
                    else:
                        logger.fdebug(
                            'Issue Number %s does NOT exist within this pack.'
                            ' Skipping' % IssueNumber
                        )
                        return None
            except Exception as e:
                logger.error(
                    'Unable to identify pack range for %s. Error returned: %s'
                    % (entry['title'], e)
                )
                return None
            # pack support.
            nowrite = False
            if 'DDL' in nzbprov:
                nzbid = str(entry.get('id') or entry.get('link'))
                if 'GetComics' in nzbprov and not str(entry['link']).startswith(
                    ('http://', 'https://')
                ):
                    entry['link'] = 'https://getcomics.info/?p=%s' % nzbid
            else:
                nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
            if all([manual is not True, alt_match is False]):
                downloadit = True
            else:
                for x in mylar.COMICINFO:
                    if (
                        all(
                            [
                                x['link'] == entry['link'],
                                x['tmpprov'] == tmpprov,
                            ]
                        )
                        or all(
                            [x['nzbid'] == nzbid, x['newznab'] == newznab_host]
                        )
                        or all(
                            [x['nzbid'] == nzbid, x['torznab'] == torznab_host]
                        )
                    ):
                        nowrite = True
                        break

            if nowrite is False:
                if any(
                    [
                        nzbprov == 'experimental',
                        'newznab' in nzbprov,
                    ]
                ):
                    tprov = nzbprov
                    kind = 'usenet'
                    if newznab_host is not None:
                        tprov = newznab_host[0]
                else:
                    tprov = nzbprov
                    kind = 'torrent'
                    if torznab_host is not None:
                        tprov = torznab_host[0]

                return {
                    "ComicName": ComicName,
                    "ComicID": ComicID,
                    "IssueID": IssueID,
                    "ComicVolume": ComicVersion,
                    "IssueNumber": IssueNumber,
                    "IssueDate": IssueDate,
                    "comyear": comyear,
                    "SeriesYear": SeriesYear,
                    "pack": True,
                    "pack_numbers": pack_issuelist,
                    "pack_issuelist": issueid_info,
                    "modcomicname": entry['title'],
                    "oneoff": oneoff,
                    "nzbprov": nzbprov,
                    "nzbtitle": entry['title'],
                    "nzbid": nzbid,
                    "provider": tprov,
                    "link": entry['link'],
                    "pubdate": pubdate,
                    "size": comsize_m,
                    "tmpprov": tmpprov,
                    "kind": kind,
                    "SARC": SARC,
                    "booktype": booktype,
                    "IssueArcID": IssueArcID,
                    "newznab": newznab_host,
                    "torznab": torznab_host,
                    "downloadit": downloadit,
                    "ComicTitle": ComicTitle,
                    "entry": entry,
                    "provider_stat": provider_stat,
                }
        else:
            if filecomic['process_status'] == 'match':
                if cmloopit != 4:
                    logger.fdebug(
                        "issue we are looking for is : %s" % findcomiciss
                    )
                    logger.fdebug(
                        "integer value of issue we are looking for : %s"
                        % intIss
                    )
                else:
                    if intIss is None:
                        if all(
                            [
                                booktype == 'One-Shot',
                                helpers.issue_number_parser(
                                    parsed_comic['issue_number']
                                ).asInt
                                == helpers.issue_number_to_int(1, None),
                            ]
                        ):
                            intIss = helpers.issue_number_to_int(1, None)
                        elif annualize is True:
                            if parsed_comic['issue_number'] is None:
                                # if issue_number is None, assume it's #1 of the annual
                                intIss = helpers.issue_number_to_int(1, None)
                            elif len(re.sub('[^0-9]', '', parsed_comic['issue_number']).strip()) == 4:
                                intIss = helpers.issue_number_to_int(1, None)
                            else:
                                intIss = helpers.issue_number_parser(
                                    parsed_comic['issue_number']
                                ).asInt
                        else:
                            # Historical unnumbered one-shots have no canonical
                            # issue to compare.  Keep the old non-matching
                            # sentinel only for that case.
                            intIss = 9999999999
                if filecomic['justthedigits'] is not None:
                    logger.fdebug(
                        "issue we found for is : %s"
                        % filecomic['justthedigits']
                    )
                    if annualize is True and len(re.sub('[^0-9]', '', filecomic['justthedigits']).strip()) == 4:
                        comintIss = helpers.issue_number_to_int(1, None)
                    else:
                        comintIss = helpers.issue_number_parser(filecomic['justthedigits']).asInt
                    logger.fdebug(
                        "integer value of issue we have found : %s" % comintIss
                    )
                else:
                    comintIss = helpers.issue_number_to_int(11111111, None)

                # do this so that we don't touch the actual value but just
                # use it for comparisons
                if filecomic['justthedigits'] is None:
                    pc_in = None
                else:
                    pc_in = helpers.issue_number_parser(filecomic['justthedigits']).asInt
                # issue comparison now as well
                if (
                    all([intIss is not None, comintIss is not None])
                    and int(intIss) == int(comintIss)
                    or (any(
                        [
                            filecomic['booktype'] == 'TPB',
                            filecomic['booktype'] == 'GN',
                            filecomic['booktype'] == 'HC',
                            filecomic['booktype'] == 'TPB/GN/HC/One-Shot',
                        ]
                        ) and all(
                            [
                                chktpb != 0,
                                pc_in is None,
                                helpers.issue_number_parser(F_ComicVersion).asInt == intIss,
                            ]
                    ))
                    or (any(
                        [
                            filecomic['booktype'] == 'TPB',
                            filecomic['booktype'] == 'GN',
                            filecomic['booktype'] == 'HC',
                            filecomic['booktype'] == 'TPB/GN/HC/One-Shot',
                        ]
                        )  and all(
                            [
                                chktpb == 2,
                                pc_in is None,
                                cmloopit == 1,
                            ]
                    ))
                    or all([cmloopit == 4, findcomiciss is None, pc_in is None])
                    or all([cmloopit == 4, findcomiciss is None, pc_in == 1])
                    or all([cmloopit == 4, findcomiciss == 1, pc_in is None])
                ):
                    nowrite = False
                    logger.info('[nzbprov:%s] provider_stat: %s' % (nzbprov, provider_stat,))
                    if nzbprov == 'torznab' or provider_stat['type'] == 'torznab':
                        nzbid = search.generate_id(provider_stat, entry['id'], ComicName)
                    elif 'DDL' in nzbprov:
                        if 'GetComics' in nzbprov:
                            if RSS == "yes":
                                entry['id'] = entry['link']
                                entry['link'] = 'https://getcomics.info/?p=' + str(
                                    entry['id']
                                )
                                entry['filename'] = entry['title']
                            else:
                                nzbid = entry['id']
                            if '/cat/' in entry['link']:
                                entry['link'] = 'https://getcomics.info/?p=%s' % entry['id']
                        entry['title'] = entry['filename']
                        nzbid = entry['id']
                    else:
                        try:
                            logger.fdebug('title_id: %s' % (entry['id'],))
                            if 'details' in entry['id']:
                                nzbid = search.generate_id(provider_stat, entry['id'], ComicName)
                            else:
                                nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
                        except Exception as e:
                            nzbid = search.generate_id(provider_stat, entry['link'], ComicName)
                    if all([manual is not True, alt_match is False]):
                        downloadit = True
                    else:
                        for x in mylar.COMICINFO:
                            if (
                                all(
                                    [
                                        x['link'] == entry['link'],
                                        x['tmpprov'] == tmpprov,
                                    ]
                                )
                                or all(
                                    [
                                        x['nzbid'] == nzbid,
                                        x['newznab'] == newznab_host,
                                    ]
                                )
                                or all(
                                    [
                                        x['nzbid'] == nzbid,
                                        x['torznab'] == torznab_host,
                                    ]
                                )
                            ):
                                nowrite = True
                                break

                    # modify the name for annualization to be displayed properly
                    if annualize is True:
                        modcomicname = '%s Annual' % ComicName
                    else:
                        modcomicname = ComicName

                    if IssueID is None:
                        cyear = ComicYear
                    else:
                        cyear = comyear

                    if nowrite is False:
                        if any(
                            [
                                nzbprov == 'experimental',
                                'newznab' in nzbprov,
                                provider_stat['type'] == 'newznab',
                            ]
                        ):
                            tprov = nzbprov
                            kind = 'usenet'
                            if newznab_host is not None:
                                tprov = newznab_host[0]
                        else:
                            kind = 'torrent'
                            tprov = nzbprov
                            if torznab_host is not None:
                                tprov = torznab_host[0]

                        return {
                            "ComicName": ComicName,
                            "ComicID": ComicID,
                            "IssueID": IssueID,
                            "ComicVolume": ComicVersion,
                            "IssueNumber": IssueNumber,
                            "IssueDate": IssueDate,
                            "comyear": cyear,
                            "pack": False,
                            "pack_numbers": None,
                            "pack_issuelist": None,
                            "modcomicname": modcomicname,
                            "oneoff": oneoff,
                            "nzbprov": nzbprov,
                            "provider": tprov,
                            "nzbtitle": entry['title'],
                            "nzbid": nzbid,
                            "link": entry['link'],
                            "pubdate": pubdate,
                            "size": comsize_m,
                            "tmpprov": tmpprov,
                            "kind": kind,
                            "booktype": booktype,
                            "SARC": SARC,
                            "IssueArcID": IssueArcID,
                            "newznab": newznab_host,
                            "torznab": torznab_host,
                            "downloadit": downloadit,
                            "ComicTitle": ComicTitle,
                            "entry": entry,
                            "provider_stat": provider_stat,
                            # Add this line to preserve the search_instance_id
                            "search_instance_id": entry.get('search_instance_id')
                        }
                else:
                    #log2file = log2file + "issues don't match.." + "\n"
                    downloadit = False
                    #foundc['status'] = False
        return None

    def checker(self, entries, is_info=None):
        mylar.COMICINFO = []
        hold_the_matches = []

        #logger.fdebug('entries: %s' % (entries,))
        for entry in entries:
            try:
                maybe_value = self._process_entry(entry, is_info)
            except Exception as err:
                logger.warn(
                    '[SEARCH-PARSER] Ignoring malformed result %s: %s'
                    % (entry.get('title', entry), err)
                )
                continue
            if maybe_value is not None:
                mylar.COMICINFO.append(maybe_value)
                hold_the_matches.append(maybe_value)

        #logger.fdebug('returning hold_the_matches: %s' % (hold_the_matches,))
        return hold_the_matches

    def check_for_first_result(self, entries, is_info, prefer_pack=False):
        candidate = None
        for entry in entries:
            try:
                maybe_value = self._process_entry(entry, is_info)
            except Exception as err:
                logger.warn(
                    '[SEARCH-PARSER] Ignoring malformed result %s: %s'
                    % (entry.get('title', entry), err)
                )
                continue
            #logger.fdebug('maybe_value: %s' % maybe_value)
            if maybe_value is not None:
                # If we have a value which matches our pack/not-pack
                # preference, return it: otherwise, store it for return if we
                # don't find a better candidate
                is_pack = maybe_value["pack"]
                if (prefer_pack and is_pack) or (not prefer_pack and not is_pack):
                    # (This reduces to prefer_pack == is_pack, but that's harder to grok)
                    return maybe_value
                candidate = maybe_value
        logger.info('candidate: %s' % candidate)
        return candidate

    def check_for_results(
        self,
        entries,
        is_info,
        prefer_pack=False,
        max_results=5,
        deprioritize_keys=None,
    ):
        """Return a bounded set of verified candidates in preference order.

        Direct-download providers can discover several release pages for the
        same issue. Keeping a small candidate set lets the caller rotate away
        from an exhausted page without accepting a weaker title match.
        """
        deprioritize_keys = deprioritize_keys or set()
        fresh_preferred = []
        fresh_fallbacks = []
        old_preferred = []
        old_fallbacks = []
        seen = set()
        for entry in entries:
            try:
                maybe_value = self._process_entry(entry, is_info)
            except Exception as err:
                logger.warn(
                    '[SEARCH-PARSER] Ignoring malformed result %s: %s'
                    % (entry.get('title', entry), err)
                )
                continue
            if maybe_value is None:
                continue

            result_entry = maybe_value.get('entry', {})
            result_key = (
                result_entry.get('link'),
                result_entry.get('id'),
            )
            if result_key in seen:
                continue
            seen.add(result_key)

            is_pack = maybe_value['pack']
            release_key = result_entry.get('link') or result_entry.get('id')
            if release_key is not None:
                release_key = str(release_key).rstrip('/')
            is_old = release_key in deprioritize_keys
            if prefer_pack == is_pack:
                bucket = old_preferred if is_old else fresh_preferred
            else:
                bucket = old_fallbacks if is_old else fresh_fallbacks
            if len(bucket) < max_results:
                bucket.append(maybe_value)
            if len(fresh_preferred) >= max_results:
                break

        return (
            fresh_preferred
            + fresh_fallbacks
            + old_preferred
            + old_fallbacks
        )[:max_results]
