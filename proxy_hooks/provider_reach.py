#!/usr/bin/python3
# coding=utf-8

#   Copyright 2025 EPAM Systems
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.

""" LiteLLM proxy hook, loaded by the LiteLLM process from its config directory """

import logging
import socket

import httpx  # pylint: disable=E0401
from fastapi import HTTPException  # pylint: disable=E0401
from litellm.integrations.custom_logger import CustomLogger  # pylint: disable=E0401

CONNECT_TIMEOUT_SECONDS = 5.0
UNREACHABLE_STATUS = 503
UNREACHABLE_MESSAGE = (
    "Could not connect to the model provider. It may be unavailable, "
    "or the API base in this model's credential may be wrong."
)

log = logging.getLogger("LiteLLM Proxy")
_httpx_async_send = httpx.AsyncClient.send


async def _send_with_bounded_connect(self, request, **kwargs):
    """ Caps only the connect phase; read/write/pool stay as LiteLLM resolved them """
    timeout = request.extensions.get("timeout")
    if timeout is not None and (
            timeout.get("connect") is None or timeout["connect"] > CONNECT_TIMEOUT_SECONDS
    ):
        request.extensions["timeout"] = {**timeout, "connect": CONNECT_TIMEOUT_SECONDS}
    return await _httpx_async_send(self, request, **kwargs)


def _failure_chain(error):
    """ The error, then each error it was raised from or while handling, newest first """
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)


def _host_name_not_found(connect_error):
    """ True when the connect failed because DNS says the name does not exist, not because DNS itself failed """
    return any(
        isinstance(cause, socket.gaierror) and cause.errno in (socket.EAI_NONAME, socket.EAI_NODATA)
        for cause in _failure_chain(connect_error)
    )


def is_provider_unreachable(error):
    """ True when nothing answered the connect or the host does not exist; the newest httpx error decides """
    newest_httpx_error = next(
        (link for link in _failure_chain(error) if isinstance(link, httpx.HTTPError)), None
    )
    if isinstance(newest_httpx_error, httpx.ConnectTimeout):
        return True
    return isinstance(newest_httpx_error, httpx.ConnectError) and _host_name_not_found(newest_httpx_error)


class ProviderReach(CustomLogger):
    """ Bounds provider connect time on every LiteLLM route and reports an unreachable provider as one clear error """

    def __init__(self):
        super().__init__()
        httpx.AsyncClient.send = _send_with_bounded_connect

    async def async_post_call_failure_hook(
            self, request_data, original_exception, user_api_key_dict, traceback_str=None,
    ):
        """ Tells clients not to retry an unreachable provider; /v1/messages serialises the exception itself """
        if not is_provider_unreachable(original_exception):
            return None
        log.warning("Model provider unreachable, reported as %s: %s", UNREACHABLE_STATUS, original_exception)
        original_exception.message = UNREACHABLE_MESSAGE
        original_exception.status_code = UNREACHABLE_STATUS
        return HTTPException(
            status_code=UNREACHABLE_STATUS,
            detail={"error": {
                "message": UNREACHABLE_MESSAGE,
                "type": "provider_unreachable",
                "code": str(UNREACHABLE_STATUS),
            }},
            headers={"x-should-retry": "false"},
        )


provider_reach = ProviderReach()
