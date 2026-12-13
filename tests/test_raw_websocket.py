import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from proxy import cf_websocket
from proxy.raw_websocket import RawWebSocket, WsHandshakeError, _xor_mask


def _raw_frame(opcode, data, fin=True):
    b0 = (0x80 if fin else 0x00) | opcode
    n = len(data)
    if n < 126:
        return bytes([b0, n]) + data
    if n < 65536:
        return bytes([b0, 126]) + n.to_bytes(2, 'big') + data
    return bytes([b0, 127]) + n.to_bytes(8, 'big') + data


async def _hang():
    await asyncio.Future()


class _NullWriter:
    def write(self, data):
        pass

    async def drain(self):
        pass


def _recv(chunks, cls=RawWebSocket):
    async def _run():
        reader = asyncio.StreamReader()
        for chunk in chunks:
            reader.feed_data(chunk)
        reader.feed_eof()
        ws = cls(reader, _NullWriter())
        return ws, await ws.recv()

    return asyncio.run(_run())


class XorMaskTest(unittest.TestCase):
    def test_matches_bytewise_xor_at_fast_path_and_frame_boundaries(self):
        for length in (0, 1, 2, 3, 4, 5, 125, 126, 127, 255, 511, 512, 513, 514, 515,
                       16384, 65535, 65536, 65537, 1024 * 1024 + 3):
            data = (bytes(range(256)) * (length // 256 + 1))[:length]
            for mask in (b'\x00' * 4, b'\xff' * 4, b'\x01\x7f\x80\xff'):
                with self.subTest(length=length, mask=mask):
                    expected = bytes(value ^ mask[index % 4] for index, value in enumerate(data))
                    self.assertEqual(_xor_mask(data, mask), expected)

    def test_roundtrip(self):
        data = bytes(range(256)) * 3
        mask = b'\x01\x02\x03\x04'
        self.assertEqual(_xor_mask(_xor_mask(data, mask), mask), data)

    def test_empty_payload(self):
        self.assertEqual(_xor_mask(b'', b'\x01\x02\x03\x04'), b'')


class BuildFrameTest(unittest.TestCase):
    def test_masked_frame_wire_format_across_all_length_encodings(self):
        mask = b'\x01\x7f\x80\xff'
        for length in (1, 125, 126, 511, 512, 513, 65535, 65536, 65537):
            payload = (bytes(range(256)) * (length // 256 + 1))[:length]
            with self.subTest(length=length), patch('proxy.raw_websocket.os.urandom', return_value=mask):
                frame = RawWebSocket._build_frame(RawWebSocket.OP_BINARY, payload, mask=True)
                if length < 126:
                    header = bytes([0x82, 0x80 | length])
                elif length < 65536:
                    header = b'\x82\xfe' + length.to_bytes(2, 'big')
                else:
                    header = b'\x82\xff' + length.to_bytes(8, 'big')
                masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
                self.assertEqual(frame, header + mask + masked)

    def test_short_unmasked_frame(self):
        self.assertEqual(
            RawWebSocket._build_frame(RawWebSocket.OP_BINARY, b'abc'),
            b'\x82\x03abc',
        )

    def test_extended_length_selects_16bit_header(self):
        frame = RawWebSocket._build_frame(RawWebSocket.OP_BINARY, b'x' * 200)
        self.assertEqual(frame[:2], b'\x82\x7e')
        self.assertEqual(int.from_bytes(frame[2:4], 'big'), 200)

    def test_masked_frame_sets_mask_bit_and_is_reversible(self):
        payload = b'payload'
        frame = RawWebSocket._build_frame(
            RawWebSocket.OP_BINARY, payload, mask=True)
        self.assertTrue(frame[1] & 0x80)
        self.assertEqual(_xor_mask(frame[6:], frame[2:6]), payload)


class RecvTest(unittest.TestCase):
    def test_returns_unfragmented_message(self):
        _, msg = _recv([_raw_frame(RawWebSocket.OP_BINARY, b'hello')])
        self.assertEqual(msg, b'hello')

    def test_reassembles_fragmented_message(self):
        _, msg = _recv([
            _raw_frame(RawWebSocket.OP_BINARY, b'AAA', False),
            _raw_frame(RawWebSocket.OP_CONT, b'BBB', False),
            _raw_frame(RawWebSocket.OP_CONT, b'CCC', True),
        ])
        self.assertEqual(msg, b'AAABBBCCC')

    def test_control_frame_between_fragments_is_skipped(self):
        _, msg = _recv([
            _raw_frame(RawWebSocket.OP_BINARY, b'AAA', False),
            _raw_frame(RawWebSocket.OP_PONG, b''),
            _raw_frame(RawWebSocket.OP_CONT, b'BBB', True),
        ])
        self.assertEqual(msg, b'AAABBB')

    def test_close_frame_returns_none(self):
        ws, msg = _recv([_raw_frame(RawWebSocket.OP_CLOSE, b'\x03\xe8')])
        self.assertIsNone(msg)
        self.assertTrue(ws._closed)

    def test_oversized_frame_is_rejected_before_reading_payload(self):
        header = bytes([0x82, 127]) + (1 << 40).to_bytes(8, 'big')
        with self.assertRaises(ConnectionError):
            _recv([header])

    def test_reassembled_message_exceeding_limit_is_rejected(self):
        class _Capped(RawWebSocket):
            __slots__ = ()
            MAX_MESSAGE_LEN = 1500

        chunk = b'x' * 1024
        with self.assertRaises(ConnectionError):
            _recv([
                _raw_frame(RawWebSocket.OP_BINARY, chunk, False),
                _raw_frame(RawWebSocket.OP_CONT, chunk, False),
            ], cls=_Capped)


class ParseCloseTest(unittest.TestCase):
    def test_known_code_gets_name(self):
        code, reason = RawWebSocket._parse_close(b'\x03\xe8bye')
        self.assertEqual(code, 1000)
        self.assertIn('normal', reason)

    def test_empty_payload(self):
        self.assertEqual(RawWebSocket._parse_close(b''), (None, ''))


class CloseTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_when_close_operation_finishes_is_not_lost(self):
        for operation in ('drain', 'wait_closed'):
            with self.subTest(operation=operation):
                task = None

                async def finish_and_cancel():
                    task.cancel()

                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                getattr(writer, operation).side_effect = finish_and_cancel
                ws = RawWebSocket(asyncio.StreamReader(), writer)
                task = asyncio.create_task(ws.close())
                with self.assertRaises(asyncio.CancelledError):
                    await task
                writer.close.assert_called_once()
                writer.wait_closed.assert_awaited_once()

    async def test_peer_close_still_closes_transport_without_another_close_frame(self):
        reader = asyncio.StreamReader()
        reader.feed_data(_raw_frame(RawWebSocket.OP_CLOSE, b'\x03\xe8'))
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        ws = RawWebSocket(reader, writer)

        self.assertIsNone(await ws.recv())
        await ws.close()

        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        self.assertEqual(writer.write.call_count, 1)

    async def test_repeated_close_sends_only_one_close_frame(self):
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        ws = RawWebSocket(asyncio.StreamReader(), writer)

        await ws.close()
        await ws.close()

        self.assertTrue(ws._closed)
        self.assertEqual(writer.write.call_count, 1)
        writer.close.assert_called()

    async def test_cancelling_close_during_drain_still_closes_transport(self):
        draining = asyncio.Event()

        async def drain():
            draining.set()
            await asyncio.Future()

        writer = Mock(drain=AsyncMock(side_effect=drain), wait_closed=AsyncMock())
        ws = RawWebSocket(asyncio.StreamReader(), writer)
        task = asyncio.create_task(ws.close())
        try:
            await asyncio.wait_for(draining.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            writer.close.assert_called_once()
            writer.wait_closed.assert_awaited_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_silent_peer_does_not_hold_close_until_tls_shutdown_timeout(self):
        # TLS wait_closed() waits for the peer's close_notify for up to 30s
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock(side_effect=_hang))
        ws = RawWebSocket(asyncio.StreamReader(), writer)

        with patch.object(RawWebSocket, 'CLOSE_TIMEOUT', .01):
            await asyncio.wait_for(ws.close(), 1)

        writer.close.assert_called_once()
        writer.transport.abort.assert_called_once()

    async def test_peer_that_stopped_reading_does_not_hold_close_in_drain(self):
        writer = Mock(drain=AsyncMock(side_effect=_hang), wait_closed=AsyncMock())
        ws = RawWebSocket(asyncio.StreamReader(), writer)

        with patch.object(RawWebSocket, 'CLOSE_TIMEOUT', .01):
            await asyncio.wait_for(ws.close(), 1)

        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()
        writer.transport.abort.assert_not_called()

    async def test_failing_abort_after_timeout_does_not_escape_close(self):
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock(side_effect=_hang))
        writer.transport.abort.side_effect = RuntimeError('transport already gone')
        ws = RawWebSocket(asyncio.StreamReader(), writer)

        with patch.object(RawWebSocket, 'CLOSE_TIMEOUT', .01):
            await asyncio.wait_for(ws.close(), 1)

        writer.transport.abort.assert_called_once()

    async def test_cancelling_close_during_wait_closed_propagates_without_hanging(self):
        waiting = asyncio.Event()

        async def wait_closed():
            waiting.set()
            await asyncio.Future()

        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock(side_effect=wait_closed))
        ws = RawWebSocket(asyncio.StreamReader(), writer)
        task = asyncio.create_task(ws.close())
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        writer.close.assert_called_once()
        writer.transport.abort.assert_called_once()


class HandshakeErrorTest(unittest.TestCase):
    def test_redirect_status_codes(self):
        for code in (301, 302, 303, 307, 308):
            self.assertTrue(WsHandshakeError(code, '').is_redirect)
        for code in (0, 200, 429, 502):
            self.assertFalse(WsHandshakeError(code, '').is_redirect)


class HandshakeCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_init_send_failure_or_cancellation_aborts_transport(self):
        for error in (ConnectionResetError(), asyncio.CancelledError()):
            with self.subTest(error=type(error)):
                writer = Mock(drain=AsyncMock(side_effect=error))
                ws = RawWebSocket(asyncio.StreamReader(), writer)
                with self.assertRaises(type(error)):
                    await ws.send_init(b'init')
                writer.transport.abort.assert_called_once()
                self.assertTrue(ws._closed)

    async def test_cancelling_pending_upgrade_closes_socket(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        started = asyncio.Event()

        async def drain():
            started.set()

        writer.drain.side_effect = drain
        with patch('proxy.raw_websocket.asyncio.open_connection',
                   AsyncMock(return_value=(reader, writer))), \
                patch('proxy.raw_websocket.set_sock_opts'):
            task = asyncio.create_task(RawWebSocket.connect('192.0.2.1', 'example.org'))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        writer.transport.abort.assert_called_once()

    async def test_failed_upgrade_closes_socket(self):
        for error in (ConnectionResetError(), asyncio.TimeoutError()):
            with self.subTest(error=type(error)):
                reader = Mock(readline=AsyncMock(side_effect=error))
                writer = Mock(drain=AsyncMock())
                with patch('proxy.raw_websocket.asyncio.open_connection',
                           AsyncMock(return_value=(reader, writer))), \
                        patch('proxy.raw_websocket.set_sock_opts'):
                    with self.assertRaises(type(error)):
                        await RawWebSocket.connect('192.0.2.1', 'example.org')
                writer.transport.abort.assert_called_once()


class CfDomainTimeoutTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        cf_websocket.reset_cf_timeouts()
        self.addCleanup(cf_websocket.reset_cf_timeouts)

    async def connect(self, *hosts, secure=True):
        return await cf_websocket.connect_cf_domains(((h, h) for h in hosts), secure=secure, label='test')

    async def test_clients_dial_in_parallel_and_http_responses_do_not_throttle(self):
        statuses = iter((101, 429, 101, 503, 429))
        started = asyncio.Queue()
        release = asyncio.Event()

        async def dial(host, *args, **kwargs):
            if host == 'preferred':
                status = next(statuses)
                started.put_nowait(host)
                await release.wait()
                if status != 101:
                    raise WsHandshakeError(status, 'unavailable')
            return object()

        with patch.object(RawWebSocket, 'connect', side_effect=dial):
            clients = [asyncio.create_task(self.connect('preferred', 'other')) for _ in range(5)]
            try:
                for _ in clients:
                    await asyncio.wait_for(started.get(), 1)
                release.set()
                results = await asyncio.gather(*clients)
                self.assertCountEqual([name for _, name in results], ['preferred'] * 2 + ['other'] * 3)
            finally:
                for task in clients:
                    task.cancel()
                await asyncio.gather(*clients, return_exceptions=True)
        with patch.object(RawWebSocket, 'connect', return_value=object()):
            self.assertEqual((await self.connect('preferred'))[1], 'preferred')

    async def test_five_timeouts_cover_five_domains_and_cooldown_is_per_mode(self):
        hosts = ('a', 'http-error', 'b', 'c', 'd', 'e', 'f')
        responses = [asyncio.TimeoutError(), WsHandshakeError(503, 'unavailable'),
                     TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(),
                     WsHandshakeError(429, 'busy'), object()]
        with patch.object(RawWebSocket, 'connect', side_effect=responses) as dial:
            self.assertIsNone(await self.connect(*hosts))
            self.assertEqual((await self.connect(*hosts))[1], 'b')
            self.assertEqual(
                [(call.args[0], call.kwargs['secure'], call.kwargs['timeout'])
                 for call in dial.await_args_list],
                [('a', True, 3), ('http-error', False, 3), ('b', False, 3),
                 ('c', True, 5), ('d', False, 5), ('e', True, 10),
                 ('http-error', True, 3), ('b', True, 3)],
            )

    async def test_timeout_retries_same_domain_and_successes_set_first_mode(self):
        ws = object()
        with patch.object(RawWebSocket, 'connect',
                          side_effect=[TimeoutError(), ws, ws, TimeoutError(), ws]) as dial:
            self.assertEqual(await self.connect('a'), (ws, 'a'))
            self.assertEqual(await self.connect('b'), (ws, 'b'))
            self.assertEqual(await self.connect('b'), (ws, 'b'))
            self.assertEqual(
                [(call.args[0], call.kwargs['secure']) for call in dial.await_args_list],
                [('a', True), ('a', False), ('b', False), ('b', False), ('b', True)],
            )

    async def test_single_domain_tries_other_mode_on_timeout_or_cooldown(self):
        ws = object()
        responses = [WsHandshakeError(503, 'unavailable'), TimeoutError(),
                     WsHandshakeError(503, 'unavailable'), ws]
        with patch.object(RawWebSocket, 'connect', side_effect=responses) as dial:
            self.assertIsNone(await self.connect('a'))
            self.assertIsNone(await self.connect('a'))
            self.assertEqual(await self.connect('a'), (ws, 'a'))
            self.assertEqual([call.kwargs['secure'] for call in dial.await_args_list],
                             [True, True, False, False])

    async def test_timeout_retry_skips_to_other_front_without_waiting(self):
        with patch.object(cf_websocket, 'CF_TIMEOUT_COOLDOWN', 0), \
                patch.object(RawWebSocket, 'connect', side_effect=asyncio.TimeoutError()):
            self.assertIsNone(await self.connect('a', secure=False))

        started, release = asyncio.Event(), asyncio.Event()

        async def dial(host, *args, **kwargs):
            if host == 'a':
                started.set()
                await release.wait()
                raise WsHandshakeError(429, 'busy')
            return object()

        with patch.object(RawWebSocket, 'connect', side_effect=dial) as connect:
            retry = asyncio.create_task(self.connect('a', secure=False))
            try:
                await asyncio.wait_for(started.wait(), 1)
                result = await asyncio.wait_for(self.connect('a', 'b', secure=False), 1)
                self.assertEqual(result[1], 'b')
                self.assertEqual(
                    [(call.args[0], call.kwargs['secure']) for call in connect.await_args_list],
                    [('a', False), ('b', False)],
                )
            finally:
                release.set()
                await retry
        with patch.object(RawWebSocket, 'connect', return_value=object()):
            self.assertEqual((await self.connect('a', secure=False))[1], 'a')

    async def test_cancelling_timeout_retry_releases_it_for_next_client(self):
        with patch.object(cf_websocket, 'CF_TIMEOUT_COOLDOWN', 0), \
                patch.object(RawWebSocket, 'connect', side_effect=asyncio.TimeoutError()):
            await self.connect('a')
        started = asyncio.Event()

        async def dial(*args, **kwargs):
            started.set()
            await asyncio.Future()

        with patch.object(RawWebSocket, 'connect', side_effect=dial):
            retry = asyncio.create_task(self.connect('a'))
            await asyncio.wait_for(started.wait(), 1)
            retry.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await retry
        with patch.object(RawWebSocket, 'connect', return_value=object()) as connect:
            self.assertEqual((await self.connect('a'))[1], 'a')
            connect.assert_awaited_once_with('a', 'a', path='/apiws', secure=True, timeout=3.0)


    async def test_immediate_connect_error_pauses_domain_until_it_expires(self):
        clock = Mock()
        clock.now = 1000.0
        clock.monotonic = lambda: clock.now
        ws = object()
        with patch.object(cf_websocket, 'time', clock), \
                patch.object(RawWebSocket, 'connect',
                             side_effect=[OSError(22, 'duplicate name'), ws]) as dial:
            self.assertIsNone(await self.connect('dead.example', secure=False))
            self.assertIsNone(await self.connect('dead.example', secure=False))
            self.assertEqual(dial.await_count, 1)

            clock.now += cf_websocket.CF_ERROR_COOLDOWN + 0.001
            self.assertEqual(
                (await self.connect('dead.example', secure=False))[1],
                'dead.example')
            self.assertEqual(dial.await_count, 2)
        self.assertNotIn(('dead.example', False), cf_websocket._cf_timeout_until)

    async def test_immediate_error_pauses_only_the_failing_mode(self):
        clock = Mock()
        clock.now = 0.0
        clock.monotonic = lambda: clock.now
        with patch.object(cf_websocket, 'time', clock), \
                patch.object(RawWebSocket, 'connect',
                             side_effect=OSError(10061, 'connection refused')) as dial:
            await self.connect('dead.example', secure=False)
        self.assertIn(('dead.example', False), cf_websocket._cf_timeout_until)
        self.assertNotIn(('dead.example', True), cf_websocket._cf_timeout_until)
        self.assertEqual([call.kwargs['secure'] for call in dial.await_args_list],
                         [False])


if __name__ == '__main__':
    unittest.main()
