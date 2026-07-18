"""DDL queue worker functions."""

import datetime
import os
import re
import threading
import time

import mylar
from .. import logger, helpers
from mylar import db, getcomics
from mylar.downloaders import mediafire, mega, pixeldrain


_DOWNLOAD_LOCKS = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()


def _download_record_lock(record_id):
    """Return the process-local lock that serializes one ddl_info row."""
    with _DOWNLOAD_LOCKS_GUARD:
        return _DOWNLOAD_LOCKS.setdefault(str(record_id), threading.Lock())


def ddl_worker_count():
    """Return the bounded number of concurrent direct-download workers."""
    raw_count = os.environ.get('MYLAR_DDL_WORKERS', '1')
    try:
        worker_count = int(raw_count)
    except (TypeError, ValueError):
        logger.warn(
            '[DDL-QUEUE] Invalid MYLAR_DDL_WORKERS value %r; using 1 worker.',
            raw_count,
        )
        return 1
    return max(1, min(worker_count, 4))


def _single_file_pack_matches_trigger(item, filename):
    """Reject a pack response that is visibly a different single issue."""
    try:
        if item['comicinfo'][0]['pack'] is not True:
            return True
        downloaded_issue = helpers.ddl_single_file_issue_number(filename)
        if downloaded_issue is None:
            return True
        try:
            requested_issue = helpers.issue_number_parser(
                item['comicinfo'][0]['IssueNumber']
            ).asInt
        except Exception:
            requested_issue = int(
                round(float(item['comicinfo'][0]['IssueNumber']) * 1000)
            )
        return downloaded_issue == requested_issue
    except (KeyError, TypeError, ValueError):
        return True


def ddl_downloader(queue):
    """Supervise a small pool of direct-download workers."""
    worker_count = ddl_worker_count()
    mylar.DDL_WORKER_COUNT = worker_count
    link_type_failure = {}
    if worker_count == 1:
        return _ddl_worker(queue, link_type_failure)

    logger.info('[DDL-QUEUE] Starting %s concurrent download workers.', worker_count)
    workers = []
    for worker_number in range(1, worker_count + 1):
        worker = threading.Thread(
            target=_ddl_worker,
            args=(queue, link_type_failure),
            name='DDL-QUEUE-%s' % worker_number,
        )
        worker.start()
        workers.append(worker)
    for worker in workers:
        worker.join()


def _ddl_worker(queue, link_type_failure):
    myDB = db.DBConnection()
    while True:
        if mylar.DDL_LOCK is True:
            time.sleep(5)

        elif mylar.DDL_LOCK is False and queue.qsize() >= 1:
            item = queue.get(True)

            if item == 'exit':
                logger.info('Cleaning up workers for shutdown')
                break

            record_lock = _download_record_lock(item['id'])
            record_lock.acquire()
            current = myDB.selectone(
                'SELECT status FROM ddl_info WHERE id=?', [item['id']]
            ).fetchone()
            if current is not None and current['status'] == 'Completed':
                logger.info(
                    '[DDL-QUEUE] Skipping duplicate completed queue item: %s',
                    item['id'],
                )
                record_lock.release()
                continue

            if item['id'] not in mylar.DDL_QUEUED:
                mylar.DDL_QUEUED.append(item['id'])

            try:
                link_type_failure[item['id']].append(item['link_type_failure'])
            except Exception:
                pass

            logger.info('Now loading request from DDL queue: %s' % item['series'])

            ctrlval = {'id':      item['id']}
            val = {'status':       'Downloading',
                   'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}
            myDB.upsert('ddl_info', val, ctrlval)

            if item['site'] == 'DDL(GetComics)':
                try:
                    remote_filesize = item['remote_filesize']
                except Exception:
                    try:
                        remote_filesize = helpers.human2bytes(re.sub('/s', '', item['size'][:-1]).strip())
                    except Exception:
                        remote_filesize = 0

                if any([item['link_type'] == 'GC-Main', item['link_type'] == 'GC_Mirror']):
                    ddz = getcomics.GC()
                    ddzstat = ddz.downloadit(item['id'], item['link'], item['mainlink'], item['resume'], item['issueid'], remote_filesize)
                elif item['link_type'] == 'GC-Mega':
                    meganz = mega.MegaNZ()
                    ddzstat = meganz.ddl_download(item['link'], None, item['id'], item['issueid'], item['link_type'])
                elif item['link_type'] == 'GC-Media':
                    mediaf = mediafire.MediaFire()
                    ddzstat = mediaf.ddl_download(item['link'], item['id'], item['issueid'])
                elif item['link_type'] == 'GC-Pixel':
                    pdrain = pixeldrain.PixelDrain()
                    ddzstat = pdrain.ddl_download(item['link'], item['id'], item['issueid'])

            elif item['site'] == 'DDL(External)':
                meganz = mega.MegaNZ()
                ddzstat = meganz.ddl_download(item['link'], item['filename'], item['id'], item['issueid'], item['link_type'])

            if ddzstat['success'] and ddzstat['filename'] is not None:
                filecondition = helpers.check_file_condition(ddzstat['path'])
                if not filecondition['status']:
                    logger.warn(f"CRC Check: File {ddzstat['path']} failed condition check ({filecondition['quality']}).  Marking as failed.")
                    ddzstat['success'] = False
                    ddzstat['link_type_failure'] = item['link_type']

            if (
                ddzstat['success']
                and ddzstat['filename'] is not None
                and not _single_file_pack_matches_trigger(
                    item, ddzstat['filename']
                )
            ):
                logger.warn(
                    '[DDL-PACK-SAFETY] Downloaded file %s is visibly a '
                    'different issue from requested issue %s. Refusing to '
                    'post-process it as the watched series.',
                    ddzstat['filename'],
                    item['comicinfo'][0].get('IssueNumber'),
                )
                try:
                    os.remove(ddzstat['path'])
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warn(
                        '[DDL-PACK-SAFETY] Unable to remove rejected file %s: %s',
                        ddzstat['path'],
                        e,
                    )
                ddzstat['success'] = False
                ddzstat['links_exhausted'] = True
                ddzstat['link_type_failure'] = item['link_type']

            if ddzstat['success'] is True:
                tdnow = datetime.datetime.now()
                nval = {'status':  'Completed',
                        'updated_date': tdnow.strftime('%Y-%m-%d %H:%M')}
                myDB.upsert('ddl_info', nval, ctrlval)

            if all([ddzstat['success'] is True, mylar.CONFIG.POST_PROCESSING is True]):
                try:
                    if ddzstat['filename'] is None:
                        logger.info('%s successfully downloaded - now initiating post-processing for %s.' % (os.path.basename(ddzstat['path']), ddzstat['path']))
                        mylar.PP_QUEUE.put({'nzb_name':     os.path.basename(ddzstat['path']),
                                            'nzb_folder':   ddzstat['path'],
                                            'failed':       False,
                                            'issueid':      None,
                                            'comicid':      item['comicid'],
                                            'apicall':      True,
                                            'ddl':          True,
                                            'download_info': {'provider': 'DDL', 'id': item['id']}})
                    else:
                        logger.info('%s successfully downloaded - now initiating post-processing for %s' % (ddzstat['filename'], ddzstat['path']))
                        mylar.PP_QUEUE.put({'nzb_name':     ddzstat['filename'],
                                            'nzb_folder':   ddzstat['path'],
                                            'failed':       False,
                                            'issueid':      item['issueid'],
                                            'comicid':      item['comicid'],
                                            'apicall':      True,
                                            'ddl':          True,
                                            'download_info': {'provider': 'DDL', 'id': item['id']}})
                except Exception as e:
                    logger.error('process error: %s [%s]' %(e, ddzstat))

                mylar.DDL_QUEUED.remove(item['id'])
                try:
                    link_type_failure.pop(item['id'])
                except KeyError:
                    pass

                try:
                    pck_cnt = 0
                    if item['comicinfo'][0]['pack'] is True:
                        logger.fdebug('[PACK DETECTION] Attempting to remove issueids from the pack dont-queue list')
                        for x,y in dict(mylar.PACK_ISSUEIDS_DONT_QUEUE).items():
                            if y == item['id']:
                                pck_cnt +=1
                                del mylar.PACK_ISSUEIDS_DONT_QUEUE[x]
                        logger.fdebug('Successfully removed %s issueids from pack queue list as download is completed.' % pck_cnt)
                except Exception:
                    pass

                ddl_cleanup(item['id'])

            elif all([ddzstat['success'] is True, mylar.CONFIG.POST_PROCESSING is False]):
                path = ddzstat['path']
                if ddzstat['filename'] is not None:
                    path = os.path.join(path, ddzstat['filename'])
                logger.info('File successfully downloaded. Post Processing is not enabled - item retained here: %s' % (path,))
                ddl_cleanup(item['id'])
            else:
                if item['site'] == 'DDL(GetComics)':
                    try:
                        ltf = ddzstat['links_exhausted']
                    except KeyError:
                        logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['link_type'], ddzstat))
                        try:
                            link_type_failure[item['id']].append(item['link_type'])
                        except KeyError:
                            link_type_failure[item['id']] = [item['link_type']]
                        logger.fdebug('[%s] link_type_failure: %s' % (item['id'], link_type_failure))
                        ggc = getcomics.GC(comicid=item['comicid'], issueid=item['issueid'], oneoff=item['oneoff'])
                        retry_result = ggc.parse_downloadresults(
                            item['id'],
                            item['mainlink'],
                            item['comicinfo'],
                            item['packinfo'],
                            link_type_failure[item['id']],
                        )
                        if (
                            retry_result
                            and retry_result.get('links_exhausted') is not None
                        ):
                            _finalize_exhausted_getcomics(
                                myDB,
                                item,
                                ctrlval,
                                link_type_failure,
                            )
                    else:
                        _finalize_exhausted_getcomics(
                            myDB,
                            item,
                            ctrlval,
                            link_type_failure,
                        )
                else:
                    logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['site'], ddzstat))
                    myDB.action('DELETE FROM ddl_info where id=?', [item['id']])
                    mylar.search.FailedMark(item['issueid'], item['comicid'], item['id'], ddzstat['filename'], item['site'])
            record_lock.release()
        else:
            time.sleep(5)


def _finalize_exhausted_getcomics(myDB, item, ctrlval, link_type_failure):
    """Return an exhausted GetComics item to a searchable state."""
    failures = link_type_failure.get(item['id'], [])
    logger.info(
        '[REDO] Exhausted all available links [%s] for issueid %s and was not '
        'able to download anything',
        failures,
        item['issueid'],
    )
    myDB.upsert(
        'ddl_info',
        {
            'status': 'Failed',
            'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        },
        ctrlval,
    )
    helpers.reverse_the_pack_snatch(
        item['id'],
        item['comicid'],
        trigger_issueid=item['issueid'],
    )
    link_type_failure.pop(item['id'], None)
    try:
        mylar.DDL_QUEUED.remove(item['id'])
    except ValueError:
        pass
    ddl_cleanup(item['id'])


def ddl_cleanup(record_id):
    if getattr(mylar.CONFIG, 'KEEP_HTML_CACHE', False):
        logger.fdebug('[HTML-cleanup] KEEP_HTML_CACHE enabled; skipping removal for %s.', record_id)
        return

    tlnk = 'getcomics-%s.html' % record_id
    cache_path = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', tlnk)
    try:
        os.remove(cache_path)
    except FileNotFoundError:
        logger.fdebug('[HTML-cleanup] %s not found in html_cache. Nothing to remove.', tlnk)
    except Exception as e:
        logger.fdebug('[HTML-cleanup] Unable to remove %s from html_cache: %s. '
                      'Manual removal required or set `cleanup_cache=True` in the config.ini to '
                      'clean cache items on every startup. If this was a Retry - ignore this.',
                      tlnk, e)
