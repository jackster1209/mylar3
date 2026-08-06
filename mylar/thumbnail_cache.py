"""Persistent, content-versioned WebP thumbnails for the web interface."""

import hashlib
import os
import time
import uuid

from PIL import Image, ImageOps


def _target_name(source, width, height):
    stat = os.stat(source)
    signature = '%s:%s:%s:%s:%s' % (
        os.path.abspath(source), stat.st_mtime_ns, stat.st_size, width, height
    )
    digest = hashlib.sha256(signature.encode('utf-8')).hexdigest()[:20]
    return 'cover-%sx%s-%s.webp' % (width, height, digest)


def ensure(source, cache_dir, width=263, height=400):
    """Create a thumbnail atomically and return its cache-relative path."""
    if not source or not os.path.isfile(source):
        return None
    target_dir = os.path.join(cache_dir, 'thumbnails')
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, _target_name(source, width, height))
    if os.path.isfile(target):
        return os.path.join('thumbnails', os.path.basename(target))

    temporary = '%s.tmp-%s-%s' % (target, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with Image.open(source) as opened:
            image = ImageOps.exif_transpose(opened)
            image.thumbnail((int(width), int(height)), Image.Resampling.LANCZOS)
            if image.mode not in ('RGB', 'RGBA'):
                image = image.convert('RGB')
            image.save(temporary, format='WEBP', quality=82, method=4)
        os.replace(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        return None
    return os.path.join('thumbnails', os.path.basename(target))


def prune(cache_dir, max_age_days=30):
    target_dir = os.path.join(cache_dir, 'thumbnails')
    if not os.path.isdir(target_dir):
        return 0
    cutoff = time.time() - (max(1, int(max_age_days)) * 86400)
    removed = 0
    for name in os.listdir(target_dir):
        path = os.path.join(target_dir, name)
        if name.endswith('.webp') and os.path.isfile(path) and os.path.getmtime(path) < cutoff:
            os.unlink(path)
            removed += 1
    return removed
