import asyncio
import unittest
from unittest.mock import patch

from proxy import tg_ws_proxy
from proxy.config import ProxyConfig


class ListenerRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_recovers_listener_while_an_existing_client_is_connected(self):
        config = ProxyConfig(port=0, dc_redirects={}, pool_size=0, fallback_cfproxy=False)
        stop = asyncio.Event()
        clients = []

        async def echo(reader, writer, secret):
            try:
                while data := await reader.read(1024):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def wait_for_listener(previous):
            while tg_ws_proxy._server_instance is previous:
                await asyncio.sleep(.005)
            return tg_ws_proxy._server_instance

        async def connect():
            reader, writer = await asyncio.open_connection(config.host, config.port)
            clients.append(writer)
            return reader, writer

        async def assert_echo(reader, writer):
            writer.write(b'ping')
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(4), 1), b'ping')

        with patch.object(tg_ws_proxy, 'proxy_config', config), \
                patch.object(tg_ws_proxy, 'start_cfproxy_domain_refresh'), \
                patch.object(tg_ws_proxy, '_handle_client', echo), \
                patch.object(tg_ws_proxy, 'LISTENER_CHECK_INTERVAL', .01), \
                patch.object(tg_ws_proxy, 'LISTENER_RESTART_DELAY', .01):
            proxy = asyncio.create_task(tg_ws_proxy._run(stop))
            try:
                initial = await asyncio.wait_for(wait_for_listener(None), 1)
                config.port = initial.sockets[0].getsockname()[1]
                first_reader, first_writer = await connect()
                await assert_echo(first_reader, first_writer)

                initial.close()
                await asyncio.wait_for(wait_for_listener(initial), 1)

                second_reader, second_writer = await connect()
                await assert_echo(second_reader, second_writer)
                await assert_echo(first_reader, first_writer)
            finally:
                for writer in clients:
                    writer.close()
                    await writer.wait_closed()
                stop.set()
                await asyncio.wait_for(proxy, 2)
