"""Immutable identities at the acquisition and quality boundaries."""

from dataclasses import dataclass
import hashlib
import urllib.parse

from mylar.release_identity import ReleaseIdentity


def canonical_url(value):
    raw = str(value or '').strip()
    if not raw:
        return ''
    parsed = urllib.parse.urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return raw.rstrip('/')
    path = parsed.path.rstrip('/') or '/'
    return urllib.parse.urlunsplit((
        parsed.scheme.casefold(), parsed.netloc.casefold(), path,
        parsed.query, '',
    ))


def _mapping(value):
    return dict(value or {})


@dataclass(frozen=True)
class AcquisitionCandidate:
    release: ReleaseIdentity
    candidate_url: str = ''
    title: str = ''
    provider: str = ''
    variant: str = ''
    candidate_bytes: int = 0

    @classmethod
    def from_mapping(cls, value):
        data = _mapping(value)
        return cls(
            release=ReleaseIdentity.from_mapping(data),
            candidate_url=canonical_url(
                data.get('candidate_url') or data.get('source_url')
            ),
            title=str(data.get('candidate_title') or data.get('title') or ''),
            provider=str(data.get('candidate_provider') or data.get('provider') or ''),
            variant=str(data.get('candidate_variant') or data.get('variant') or ''),
            candidate_bytes=int(data.get('candidate_bytes') or data.get('bytes') or 0),
        )

    @property
    def release_key(self):
        return self.release.key


@dataclass(frozen=True)
class DownloadRoute:
    candidate_url: str
    wrapper_url: str
    target_url: str = ''
    variant: str = 'normal'
    advertised_size: str = ''
    host: str = ''
    link_type: str = ''
    release_section: str = ''
    target_host: str = ''
    native_supported: bool = False
    availability_state: str = 'advertised'
    reason: str = ''
    checked_at: str = ''

    @classmethod
    def from_mapping(cls, candidate_url, value):
        data = _mapping(value)
        # Wrapper URLs are durable database identities. Preserve their exact
        # spelling so this adapter remains compatible with rows created before
        # the typed boundary was introduced.
        wrapper_url = str(
            data.get('wrapper_url') or data.get('url') or ''
        ).strip()
        return cls(
            candidate_url=canonical_url(candidate_url),
            wrapper_url=wrapper_url,
            target_url=canonical_url(data.get('target_url')),
            variant=str(data.get('variant') or 'normal'),
            advertised_size=str(data.get('size') or '').strip(),
            host=str(data.get('host') or '').strip().casefold(),
            link_type=str(data.get('link_type') or ''),
            release_section=str(data.get('release_section') or ''),
            target_host=str(data.get('target_host') or '').strip().casefold(),
            native_supported=bool(data.get('native_supported')),
            availability_state=str(
                data.get('availability_state') or 'advertised'
            ),
            reason=str(data.get('reason') or ''),
            checked_at=str(data.get('checked_at') or ''),
        )

    @property
    def wrapper_key(self):
        return self.wrapper_key_for(self.wrapper_url)

    @staticmethod
    def wrapper_key_for(wrapper_url):
        return hashlib.sha256(
            str(wrapper_url or '').encode('utf-8')
        ).hexdigest()


@dataclass(frozen=True)
class PackSourceIdentity:
    content_key: str
    candidate_url: str
    resolved_url: str = ''
    release_key: str = ''

    @classmethod
    def create(
        cls, content_key, candidate_url, resolved_url='', release_key=''
    ):
        return cls(
            content_key=str(content_key or ''),
            candidate_url=canonical_url(candidate_url),
            resolved_url=canonical_url(resolved_url),
            release_key=str(release_key or ''),
        )

    @property
    def key(self):
        return hashlib.sha256(
            ('pack-source-v1|%s|%s|%s' % (
                self.content_key, self.candidate_url, self.resolved_url,
            )).encode('utf-8')
        ).hexdigest()
