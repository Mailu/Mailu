""" Table lookup backends for podop
"""

import aiohttp
import logging
from urllib.parse import quote

class UrlTable(object):
    """ Resolve an entry by querying a parametrized GET URL.
    """

    def __init__(self, url_pattern):
        """ url_pattern must contain a format ``{}`` so the key is injected in
        the url before the query, the ``§`` character will be replaced with
        ``{}`` for easier setup.
        """
        self.url_pattern = url_pattern.replace('§', '{}')

    def _url(self, key, ns=None):
        parts = (key,) if ns is None else (key, ns)
        if any(part in ('.', '..') for part in parts):
            raise KeyError(key)
        return self.url_pattern.format('/'.join(quote(part, safe='') for part in parts))

    async def get(self, key, ns=None):
        """ Get the given key in the provided namespace
        """
        logging.debug("Table get {}".format(key))
        async with aiohttp.ClientSession() as session:
            async with session.get(self._url(key, ns)) as request:
                if request.status == 200:
                    result = await request.json()
                    logging.debug("Table get {} is {}".format(key, result))
                    return result
                elif request.status == 404:
                    raise KeyError()
                else:
                    raise Exception(request.status)

    async def set(self, key, value, ns=None):
        """ Set a value for the given key in the provided namespace
        """
        logging.debug("Table set {} to {}".format(key, value))
        async with aiohttp.ClientSession() as session:
            await session.post(self._url(key, ns), json=value)

    async def iter(self, cat):
        """ Iterate the given key (experimental)
        """
        logging.debug("Table iter {}".format(cat))
        async with aiohttp.ClientSession() as session:
            async with session.get(self._url(cat)) as request:
                if request.status == 200:
                    result = await request.json()
                    return result
