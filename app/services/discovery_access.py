"""Effective application access, additive to the v1 contract; no credentials."""
from app import security
from app.services import resolver_advertisement, media_cache


def effective_access():
    protected=security.auth_enabled()
    def lane(public,enabled=True):
        return {'enabled':enabled,'public':not protected or public,
                'authenticationRequired':bool(protected and not public),
                'accessMode':'disabled' if not enabled else 'authenticated' if protected and not public else 'public'}
    resolver=resolver_advertisement.get_settings()
    media=media_cache.get_settings()
    return {'discovery':lane(security._public_discovery()),
            'downloads':lane(security._public_downloads()),
            'resolver':lane(security._public_resolver(),bool(resolver.get('enabled'))),
            'media':lane(security._public_media(),bool(media.get('enabled'))),
            'scope':'application','reverseProxyPolicyChecked':False,
            'authenticationMethods':['basic','bearer'] if protected else []}
