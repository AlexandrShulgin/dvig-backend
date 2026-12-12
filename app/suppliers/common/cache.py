from hashlib import sha256

from hishel import CacheStatus
from hishel.httpx import CacheClient, CacheTransport
from hishel.httpx._sync import _not_stored, _response_to_httpx, _request_to_internal, _response_to_internal


class SupplierCacheTransport(CacheTransport):
    def handle_request(self, request):
        if request.method == 'POST':
            identity = b'\0'.join((request.method.encode(), str(request.url).encode(), request.read()))
            request.extensions.setdefault('caching', {})['key'] = sha256(identity).hexdigest()
        return super().handle_request(request)

    def _handle_without_rfc(self, request, storage, key, ttl, tti):
        if request.method not in {'GET', 'HEAD', 'POST'}:
            return _not_stored(self.next_transport.handle_request(request))
        entries = [entry for entry in storage.get_entries(key) if entry.request.method == request.method]
        if entries:
            return _response_to_httpx(
                entries[0].response, CacheStatus(from_cache=True, revalidated=False, stored=False)
            )
        response = self.next_transport.handle_request(request)
        if response.status_code != 200:
            return _not_stored(response)
        entry = storage.create_entry(
            _request_to_internal(request), _response_to_internal(response), key, ttl=ttl, tti=tti
        )
        return _response_to_httpx(
            entry.response, CacheStatus(from_cache=False, revalidated=False, stored=True), upstream=response
        )


class SupplierCacheClient(CacheClient):
    def _init_transport(self, *args, **kwargs):
        transport = super()._init_transport(*args, **kwargs)
        if isinstance(transport, CacheTransport):
            return SupplierCacheTransport(transport.next_transport, storage=transport.config['storage'])
        return transport

    def _init_proxy_transport(self, *args, **kwargs):
        transport = super()._init_proxy_transport(*args, **kwargs)
        return SupplierCacheTransport(transport.next_transport, storage=transport.config['storage'])
