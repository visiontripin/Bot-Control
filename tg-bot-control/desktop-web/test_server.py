import threading
import json
from io import BytesIO
from unittest.mock import patch
from datetime import datetime
import http.client
import subprocess
import sys
from http.server import ThreadingHTTPServer
import time
import unittest
import urllib.error
from pathlib import Path
import shutil
import tempfile
from server import Runtime, Handler, BotDiskStore, MultiBotManager, compile_bot, compile_bot_full, action_text, match_action, connect_error, poll_error, parse_retry_after, rate_limit_wait_sec, TgError
from android_import import extract_lists, import_android_py, export_android_py
from animations import PRESETS, frames, validate_animation


class RuntimeTests(unittest.TestCase):
    def test_poll_and_reply(self):
        sent = []
        finished = threading.Event()
        def request(token, method, payload):
            if method == 'getMe': return {'id': 1}
            if method == 'getUpdates':
                if not sent: return [{'update_id': 1, 'message': {'chat': {'id': 12}, 'text': 'Привет'}}]
                finished.set()
                time.sleep(.01)
                return []
            if method == 'sendMessage': sent.append(payload); return {}
        r = Runtime(request)
        r.start('123:ABC', {'scenarios': [{'id': 'a', 'text': 'Ответ'}], 'buttons': [{'label': 'Привет', 'scenarioId': 'a'}]})
        self.assertTrue(finished.wait(2))
        r.stop()
        r.thread.join(2)
        self.assertEqual(sent[0]['text'], 'Ответ')
        self.assertEqual(r.status()['state'], 'stopped')

    def test_validation(self):
        r = Runtime()
        with self.assertRaises(ValueError): r.start('token', {'scenarios': [], 'buttons': []})
        with self.assertRaises(ValueError): r.start('bad/token', {'scenarios': [], 'buttons': []})
        with self.assertRaises(ValueError): r.start('123:abc', {'scenarios': [{'id':'1','text':'x'}], 'buttons':[{'label':'a','scenarioId':'1'},{'label':'a','scenarioId':'1'}]})

    def test_failure_does_not_leak_token(self):
        def fail(*args): raise RuntimeError('secret token')
        r = Runtime(fail)
        r.start('123:secret', {'scenarios': [{'id':'1','text':'x'}], 'buttons':[{'label':'a','scenarioId':'1'}]})
        r.thread.join(2)
        self.assertEqual(r.status()['state'], 'stopped')
        self.assertNotIn('secret', r.status()['error'])



class TriggerTests(unittest.TestCase):
    def test_commands_phrases_buttons_and_start(self):
        sent, completed = [], threading.Event()
        messages = ['/start', '/HELP@mybot extra', 'Привет МИР', 'нажми']
        def request(token, method, payload):
            if method == 'getMe': return {'id': 1}
            if method == 'getUpdates':
                if not sent:
                    return [{'update_id': i + 1, 'message': {'chat': {'id': 123}, 'text': text}} for i, text in enumerate(messages)]
                completed.set(); time.sleep(.01); return []
            if method == 'sendMessage': sent.append(payload); return {}
        bot = {'scenarios': [
            {'id':'start', 'text':'Добро пожаловать', 'trigger':{'type':'command','value':'/start'}},
            {'id':'help', 'text':'Помощь', 'trigger':{'type':'command','value':'/help'}},
            {'id':'phrase', 'text':'На фразу', 'trigger':{'type':'contains','value':'мир'}},
            {'id':'button', 'text':'На кнопку'}],
            'buttons':[{'label':'Нажми','scenarioId':'button'}]}
        runtime = Runtime(request)
        runtime.start('123:ABC', bot)
        self.assertTrue(completed.wait(2))
        runtime.stop(); runtime.thread.join(2)
        self.assertEqual([p['text'] for p in sent], ['Добро пожаловать','Помощь','На фразу','На кнопку'])
        self.assertEqual(sent[0]['reply_markup']['keyboard'][0][0]['text'], 'Нажми')

    def test_invalid_and_duplicate_command(self):
        runtime = Runtime()
        for trigger in [{'type':'command','value':'help'}, {'type':'command','value':'/привет'}, {'type':'contains','value':''}]:
            with self.assertRaises(ValueError):
                runtime.start('123:ABC', {'scenarios':[{'id':'1','text':'OK','trigger':trigger}], 'buttons':[]})
        bot = {'scenarios':[{'id':'1','text':'a','trigger':{'type':'command','value':'/go'}}, {'id':'2','text':'b','trigger':{'type':'command','value':'/GO'}}], 'buttons':[]}
        with self.assertRaises(ValueError): runtime.start('123:ABC', bot)

    def test_command_without_keyboard(self):
        runtime = Runtime(lambda *args: (_ for _ in ()).throw(RuntimeError()))
        runtime.start('123:ABC', {'scenarios':[{'id':'1','text':'OK','trigger':{'type':'command','value':'/go'}}], 'buttons':[]})
        runtime.thread.join(2)
        self.assertEqual(runtime.status()['state'], 'stopped')


class NewFeaturesTests(unittest.TestCase):
    def test_pack_and_inline(self):
        bot = {'scenarios': [{'id':'1','text':'','replies':['один','два'], 'links':[{'label':'Сайт','url':'https://example.com'}], 'trigger':{'type':'command','value':'/go'}}], 'buttons':[]}
        _, triggers, _ = compile_bot(bot)
        action = triggers[0][2]
        self.assertIn(action_text(action), ['один','два'])
        self.assertEqual(action['inline']['inline_keyboard'][0][0]['url'], 'https://example.com')
        bot['scenarios'][0]['links'][0]['url'] = 'javascript:alert(1)'
        with self.assertRaises(ValueError): compile_bot(bot)
        bot['scenarios'][0]['links'] = []
        bot['scenarios'][0]['replies'] = []
        with self.assertRaises(ValueError): compile_bot(bot)

    def test_extract_python_only_literal_lists(self):
        source = "import os\nos.system('this must never run')\nMY_REPLIES = ['один', 'два']\nBOT_TOKEN = 'secret'\n"
        self.assertEqual(extract_lists(source), [{'name':'MY_REPLIES','items':['один','два']}])
        with self.assertRaises(ValueError): extract_lists('def broken(')
    def test_schedule_once_per_day(self):
        bot = {'scenarios':[{'id':'1','text':'Привет'}], 'buttons':[], 'schedule':[{'id':'a','time':'09:00','chatId':'123', 'days':[0], 'scenarioId':'1'}]}
        _, _, events = compile_bot(bot)
        sent = []
        runtime = Runtime(lambda token, method, payload: sent.append((method, payload)))
        class Stop:
            count = 0
            def is_set(self): return self.count >= 2
            def wait(self, timeout): self.count += 1; return False
        with patch('server.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 9, 0)
            runtime.schedule_loop('123:abc', events, Stop())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]['chat_id'], 123)
        self.assertEqual(sent[0][1]['text'], 'Привет')
        bot['schedule'][0]['time'] = '25:00'
        with self.assertRaises(ValueError): compile_bot(bot)


class AnimationTests(unittest.TestCase):
    def spec(self, preset):
        return {'preset': preset, 'text': 'Тест {user}', 'interval': 200, 'loops': 1, 'count': 3, 'final': 'Готово', 'frames': 'Один\n---\nДва'}

    def test_all_android_text_presets(self):
        for preset in PRESETS:
            with self.subTest(preset=preset):
                spec = self.spec(preset)
                validate_animation(spec)
                result = frames(spec, 'Ира')
                self.assertTrue(result)
                self.assertLessEqual(len(result), 60)
                self.assertTrue(all(x.strip() for x in result))
        self.assertEqual(frames(self.spec('custom')), ['Один', 'Два'])
        self.assertEqual(frames(self.spec('countdown'), 'Ира')[0], 'Тест Ира\n\n⏳ 3')

    def test_invalid_animation(self):
        for patch in ({'preset': 'unknown'}, {'interval': 20}, {'interval': 199}, {'loops': True}, {'preset':'custom','frames':''}):
            spec = self.spec('spinner'); spec.update(patch)
            with self.assertRaises(ValueError): validate_animation(spec)

    def test_default_interval_is_200(self):
        validate_animation({'preset': 'spinner', 'text': 'Ок'})
        waited = []
        class Stop:
            def is_set(self): return False
            def wait(self, timeout): waited.append(timeout); return False
        runtime = Runtime(lambda token, method, payload: {'message_id': 77})
        runtime.animation_slots.acquire()
        runtime.animate('123:abc', 42, {'preset': 'custom', 'frames': 'А\n---\nБ', 'final': ''}, 'Ира', Stop())
        self.assertEqual(waited, [0.2])

    def test_send_and_edit_single_message(self):
        requests = []
        def request(token, method, payload):
            requests.append((method, payload))
            return {'message_id': 77}
        runtime = Runtime(request)
        runtime.animation_slots.acquire()
        spec = self.spec('custom')
        class Stop:
            def is_set(self): return False
            def wait(self, timeout): return False
        runtime.animate('123:abc', 42, spec, 'Ира', Stop())
        self.assertEqual([method for method, _ in requests], ['sendMessage', 'editMessageText', 'editMessageText'])
        self.assertEqual(requests[1][1]['message_id'], 77)
        self.assertEqual(requests[2][1]['text'], 'Готово')

    def test_legacy_bot_validates(self):
        runtime = Runtime(lambda *args: (_ for _ in ()).throw(RuntimeError()))
        runtime.start('123:abc', {'scenarios':[{'id':'s','name':'old','text':'Привет'}], 'buttons':[{'label':'Кнопка','scenarioId':'s'}]})
        runtime.thread.join(2)
        self.assertEqual(runtime.status()['state'], 'stopped')


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, headers=None, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        result = (response.status, response.read())
        connection.close()
        return result

    def test_assets_and_status(self):
        self.assertEqual(self.request('GET', '/')[0], 200)
        self.assertEqual(self.request('GET', '/app.js')[0], 200)
        self.assertEqual(self.request('GET', '/api/status')[0], 200)
        self.assertEqual(self.request('GET', '/server.py')[0], 404)

    def test_rejects_cross_origin_and_bad_host(self):
        headers = {'Content-Type': 'application/json', 'Origin': 'http://evil.example'}
        self.assertEqual(self.request('POST', '/api/stop', headers, '{}')[0], 403)
        self.assertEqual(self.request('GET', '/', {'Host': 'evil.example'})[0], 403)
        headers['Origin'] = f'http://127.0.0.1:{self.port}'
        self.assertEqual(self.request('POST', '/api/stop', headers, '{}')[0], 200)

    def test_simulation_and_python_import(self):
        headers = {'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{self.port}'}
        bot = {'scenarios':[{'id':'s', 'text':'OK', 'trigger':{'type':'command','value':'/go'}}], 'buttons':[]}
        status, body = self.request('POST', '/api/simulate', headers, json.dumps({'text':'/GO','bot':bot}))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['result'], 'OK')
        status, body = self.request('POST', '/api/import-python', headers, json.dumps({'source':"HELLO = ['A', 'B']"}))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['packs'][0]['items'], ['A','B'])

    def test_validate_generated_bot(self):
        headers = {'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{self.port}'}
        bot = {'format':'botcontrol', 'version':1, 'name':'Тест', 'scenarios':[{'id':'s','name':'Привет','text':'Привет!', 'trigger':{'type':'command','value':'/start'}}], 'buttons':[], 'schedule':[]}
        status, body = self.request('POST', '/api/validate-bot', headers, json.dumps({'bot':bot}))
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)['ok'])
        bot['scenarios'][0]['trigger']['value'] = 'не команда'
        status, body = self.request('POST', '/api/validate-bot', headers, json.dumps({'bot':bot}))
        self.assertEqual(status, 400)
        self.assertIn('Команда', json.loads(body)['error'])

    def test_public_bind_rejected(self):
        result = subprocess.run([sys.executable, 'server.py', '--host', '0.0.0.0', '--no-browser'], capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('private Wi-Fi', result.stderr)

class FixTests(unittest.TestCase):
    """Регрессия исправлений из рецензии: W1–W8 и кнопка «Перезапустить»."""

    BOT = {'scenarios': [{'id': 'a', 'name': 'Привет', 'text': 'Ответ', 'trigger': {'type': 'command', 'value': '/start'}}], 'buttons': []}

    def test_failed_send_does_not_drop_batch(self):
        # W1: сбой отправки одному чату не теряет остальные сообщения пакета
        received = []
        def request(token, method, payload):
            if method == 'getMe': return {'id': 1}
            if method == 'getUpdates':
                if not received:
                    return [
                        {'update_id': 1, 'message': {'chat': {'id': 1}, 'text': '/start'}},
                        {'update_id': 2, 'message': {'chat': {'id': 2}, 'text': '/start'}},
                        {'update_id': 3, 'message': {'chat': {'id': 3}, 'text': '/start'}},
                    ]
                time.sleep(.01); return []
            if method == 'sendMessage':
                if payload['chat_id'] == 2: raise RuntimeError('403: blocked by user')
                received.append(payload); return {}
            return {}
        r = Runtime(request)
        r.start('123:ABC', self.BOT)
        time.sleep(1.0)
        self.assertEqual([p['chat_id'] for p in received], [1, 3])
        st = r.status()
        self.assertEqual(st['state'], 'running')
        self.assertNotIn('Ошибка связи', st['error'])
        self.assertTrue(any('chat ID 2' in line for line in st['logs']))
        r.stop(); r.thread.join(3)

    def test_stop_is_quick_and_poll_is_short(self):
        # W2: остановка не ждёт 20-секундный long poll
        payloads = []
        def request(token, method, payload):
            if method == 'getMe': return {'id': 1}
            if method == 'getUpdates': payloads.append(payload); time.sleep(0.5); return []
            return {}
        r = Runtime(request)
        r.start('123:ABC', self.BOT)
        time.sleep(0.3)
        t0 = time.time()
        r.stop()
        r.thread.join(6)
        self.assertLess(time.time() - t0, 5)
        self.assertTrue(payloads)
        self.assertTrue(all(p.get('timeout') == 5 for p in payloads))
        self.assertEqual(r.status()['state'], 'stopped')

    def test_restart_reuses_last_token(self):
        starts = []
        def request(token, method, payload):
            if method == 'getMe': starts.append(token); return {'id': 1}
            if method == 'getUpdates': time.sleep(0.1); return []
            return {}
        r = Runtime(request)
        r.start('123:ABC', self.BOT)
        time.sleep(0.5)
        r.restart(None, None)
        time.sleep(0.5)
        self.assertEqual(r.status()['state'], 'running')
        self.assertEqual(starts, ['123:ABC', '123:ABC'])
        r.stop(); r.thread.join(3)

    def test_phrase_matches_whole_words(self):
        # W5: «кот» не срабатывает на «скот», «привет» — на «приветствую»
        bot = {'scenarios': [
            {'id': '1', 'name': 'Кот', 'text': 'Мяу', 'trigger': {'type': 'contains', 'value': 'кот'}},
            {'id': '2', 'name': 'Привет', 'text': 'Здравствуй', 'trigger': {'type': 'contains', 'value': 'привет'}}],
            'buttons': []}
        buttons, triggers, _ = compile_bot(bot)
        self.assertIsNone(match_action('скот и стадо', buttons, triggers)[1])
        self.assertIsNone(match_action('приветствую', buttons, triggers)[1])
        self.assertEqual(match_action('у нас кот', buttons, triggers)[1]['text'], 'Мяу')
        self.assertEqual(match_action('Привет!', buttons, triggers)[1]['text'], 'Здравствуй')

    def test_error_messages_are_specific(self):
        # W4/W6: токен и сеть различаются; внутренние тексты не утекают
        self.assertIn('токен', connect_error(TgError('Unauthorized', 'token')).lower())
        self.assertIn('интернет', connect_error(TgError('нет сети', 'offline')).lower())
        self.assertEqual(connect_error(RuntimeError('secret token')),
                         'Не удалось подключить бота. Проверьте токен и интернет.')
        self.assertNotIn('secret', connect_error(RuntimeError('secret token')))

    def test_extract_lists_skips_frames_and_service(self):
        # W7: кадры анимаций и служебные списки не выдаются за ответы
        source = ("INTRO_FRAMES = ['photo: https://x/y.png — подпись', 'photo: https://x/z.png']\n"
                  "ANIM_START = ['кадр один', 'кадр два']\n"
                  "SCHEDULE = ['a', 'b']\n"
                  "PHOTO_PACK = ['photo: https://x/1.png', 'photo: https://x/2.png']\n"
                  "GOOD = ['один', 'два']\n")
        self.assertEqual(extract_lists(source), [{'name': 'GOOD', 'items': ['один', 'два']}])

    def test_schedule_catchup_window(self):
        # W8: событие отрабатывает в окне допуска 10 минут, один раз в день
        bot = {'scenarios': [{'id': '1', 'text': 'Привет'}], 'buttons': [],
               'schedule': [{'id': 'a', 'time': '09:00', 'chatId': '123', 'days': [0], 'scenarioId': '1'}]}
        _, _, events = compile_bot(bot)
        sent = []
        runtime = Runtime(lambda token, method, payload: sent.append((method, payload)))
        class Stop:
            count = 0
            def is_set(self): return self.count >= 2
            def wait(self, timeout): self.count += 1; return False
        with patch('server.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 9, 7)  # на 7 минут позже
            runtime.schedule_loop('123:abc', events, Stop())
        self.assertEqual(len(sent), 1)
        # позже окна — не отправляется
        sent.clear()
        runtime = Runtime(lambda token, method, payload: sent.append((method, payload)))
        class Stop2:
            count = 0
            def is_set(self): return self.count >= 2
            def wait(self, timeout): self.count += 1; return False
        with patch('server.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 9, 11)
            runtime.schedule_loop('123:abc', events, Stop2())
        self.assertEqual(len(sent), 0)

    def test_schedule_retries_after_failure(self):
        # W8: сбой отправки — повтор в окне допуска, событие не теряется
        calls = []
        def request(token, method, payload):
            calls.append(1)
            if len(calls) == 1: raise RuntimeError('сбой сети')
            return {}
        bot = {'scenarios': [{'id': '1', 'text': 'Привет'}], 'buttons': [],
               'schedule': [{'id': 'a', 'time': '09:00', 'chatId': '123', 'days': [0], 'scenarioId': '1'}]}
        _, _, events = compile_bot(bot)
        runtime = Runtime(request)
        class Stop:
            count = 0
            def is_set(self): return self.count >= 3
            def wait(self, timeout): self.count += 1; return False
        with patch('server.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 9, 3)
            runtime.schedule_loop('123:abc', events, Stop())
        self.assertEqual(len(calls), 2)

    def test_localhost_host_accepted(self):
        # W3: http://localhost:<порт>/ работает, как и 127.0.0.1
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for host in (f'127.0.0.1:{server.server_port}', f'localhost:{server.server_port}'):
                connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                connection.request('GET', '/', headers={'Host': host})
                self.assertEqual(connection.getresponse().status, 200)
                connection.close()
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            connection.request('GET', '/', headers={'Host': 'evil.example'})
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            self.assertIn('127.0.0.1', response.read().decode('utf-8', 'replace'))
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


class RateLimit429Tests(unittest.TestCase):
    """Проверка корректной обработки HTTP 429 Too Many Requests и retry_after."""

    BOT = {'scenarios': [{'id': 'a', 'name': 'Привет', 'text': 'Ответ', 'trigger': {'type': 'command', 'value': '/start'}}], 'buttons': []}

    def test_parse_retry_after_from_json_header_and_text(self):
        self.assertEqual(parse_retry_after({'parameters': {'retry_after': 37}}), 37)
        self.assertEqual(parse_retry_after({}, headers={'Retry-After': '19'}), 19)
        self.assertEqual(parse_retry_after(description='Too Many Requests: retry after 12'), 12)
        self.assertEqual(rate_limit_wait_sec(TgError('429', 'rate_limit', 429, retry_after=9), streak=1), 10)
        self.assertEqual(rate_limit_wait_sec(TgError('429', 'rate_limit', 429, retry_after=0), streak=1), 15)
        self.assertEqual(rate_limit_wait_sec(TgError('429', 'rate_limit', 429, retry_after=0), streak=2), 30)

    def test_telegram_extracts_retry_after_from_http_429(self):
        body = json.dumps({
            'ok': False,
            'error_code': 429,
            'description': 'Too Many Requests: retry after 23',
            'parameters': {'retry_after': 23},
        }).encode()
        http_err = urllib.error.HTTPError(
            'https://api.telegram.org/bot123:ABC/getMe',
            429,
            'Too Many Requests',
            {'Retry-After': '23'},
            BytesIO(body),
        )
        with patch('urllib.request.urlopen', side_effect=http_err):
            with self.assertRaises(TgError) as ctx:
                Runtime.telegram('123:ABC', 'getMe', {})
        self.assertEqual(ctx.exception.kind, 'rate_limit')
        self.assertEqual(ctx.exception.code, 429)
        self.assertEqual(ctx.exception.retry_after, 23)
        self.assertIn('VPN', connect_error(ctx.exception))
        self.assertIn('24 с', poll_error(ctx.exception, 24))

    def test_run_waits_retry_after_on_getme_and_getupdates_and_stops_cleanly(self):
        waits = []
        calls = []

        def request(token, method, payload):
            calls.append(method)
            if method == 'getMe':
                if calls.count('getMe') == 1:
                    raise TgError('Too Many Requests: retry after 8', 'rate_limit', 429, retry_after=8)
                return {'id': 1}
            if method == 'getUpdates':
                if calls.count('getUpdates') == 1:
                    raise TgError('Too Many Requests: retry after 11', 'rate_limit', 429, retry_after=11)
                time.sleep(0.05)
                return []
            return {}

        class SpyStop(threading.Event):
            def wait(self, timeout=None):
                waits.append(timeout)
                return super().wait(0.01 if timeout and timeout > 1 else timeout)

        with patch('threading.Event', SpyStop):
            r = Runtime(request)
            r.start('123:ABC', self.BOT)
            time.sleep(0.35)
            r.stop()
            r.thread.join(2)

        self.assertGreaterEqual(calls.count('getMe'), 2)
        self.assertGreaterEqual(calls.count('getUpdates'), 2)
        self.assertIn(9, waits)   # getMe retry_after=8 -> 9s
        self.assertIn(12, waits)  # getUpdates retry_after=11 -> 12s

    def test_schedule_waits_and_retries_after_429(self):
        attempts = []

        def request(token, method, payload):
            attempts.append(method)
            if len(attempts) == 1:
                raise TgError('Too Many Requests: retry after 4', 'rate_limit', 429, retry_after=4)
            return {}

        bot = {
            'scenarios': [{'id': '1', 'text': 'Напоминание'}],
            'buttons': [],
            'schedule': [{'id': 's1', 'time': '09:00', 'chatId': '123', 'days': [0], 'scenarioId': '1'}],
        }
        _, _, events = compile_bot(bot)
        r = Runtime(request)
        waits = []

        class Stop:
            count = 0
            def is_set(self): return self.count >= 3
            def wait(self, timeout):
                waits.append(timeout)
                self.count += 1
                return False

        with patch('server.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 9, 1)
            r.schedule_loop('123:ABC', events, Stop())

        self.assertEqual(len(attempts), 2)
        self.assertIn(5, waits)  # retry_after=4 -> wait 5s

    def test_animate_retries_once_on_429_and_ignores_not_modified(self):
        calls = []

        def request(token, method, payload):
            calls.append((method, payload.get('text')))
            if len(calls) == 2:
                raise TgError('Too Many Requests: retry after 1', 'rate_limit', 429, retry_after=1)
            if len(calls) == 4:
                raise TgError('Bad Request: message is not modified', 'api', 400)
            return {'message_id': 99}

        r = Runtime(request)
        r.animation_slots.acquire()
        spec = {'preset': 'custom', 'text': 'x', 'interval': 200, 'loops': 1, 'count': 1, 'final': 'Финал', 'frames': 'Один\n---\nДва'}
        waits = []

        class Stop:
            def is_set(self): return False
            def wait(self, timeout):
                waits.append(timeout)
                return False

        r.animate('123:ABC', 42, spec, 'Ира', Stop())
        self.assertEqual([c[0] for c in calls], ['sendMessage', 'editMessageText', 'editMessageText', 'editMessageText'])
        self.assertIn(2, waits)  # retry_after=1 -> wait 2s
        self.assertEqual(r.status()['error'], '')


class Stage5ParityTests(unittest.TestCase):
    """Тесты Stage 5 parity: regex, inline callback submenus, dice/media/HTML, FSM, Android .py round-trip, диски и общий мок Telegram."""

    def test_regex_dice_media_and_html_fallback(self):
        calls = []

        def request(token, method, payload):
            calls.append((method, dict(payload)))
            if method == 'sendMessage' and payload.get('parse_mode') == 'HTML':
                raise TgError("Bad Request: can't parse entities", 'api', 400)
            return {'message_id': len(calls)}

        bot = {
            'scenarios': [
                {'id': 'rx', 'name': 'Заказ', 'text': '<b>Заказ для {user}</b> ({args})', 'parseMode': 'HTML', 'trigger': {'type': 'regex', 'value': r'^заказ\s+\d+$'}},
                {'id': 'dc', 'name': 'Кубик', 'text': '', 'diceEmoji': '🎯', 'trigger': {'type': 'command', 'value': '/roll'}},
                {'id': 'md', 'name': 'Фото', 'text': 'Привет, {user}', 'media': {'type': 'photo', 'ref': 'photo_123'}, 'trigger': {'type': 'command', 'value': '/pic'}},
            ],
            'buttons': [],
        }
        buttons, triggers, _, callbacks, fsm = compile_bot_full(bot)
        r = Runtime(request)
        stop = threading.Event()
        kb = {'keyboard': [], 'resize_keyboard': True}

        r.handle_update('t', {'update_id': 1, 'message': {'chat': {'id': 10}, 'from': {'id': 10, 'first_name': 'Иван'}, 'text': 'заказ 77'}}, buttons, triggers, kb, stop, callbacks, fsm)
        r.handle_update('t', {'update_id': 2, 'message': {'chat': {'id': 10}, 'from': {'id': 10, 'first_name': 'Иван'}, 'text': '/roll'}}, buttons, triggers, kb, stop, callbacks, fsm)
        r.handle_update('t', {'update_id': 3, 'message': {'chat': {'id': 10}, 'from': {'id': 10, 'first_name': 'Иван'}, 'text': '/pic'}}, buttons, triggers, kb, stop, callbacks, fsm)

        # HTML вызвал fallback без parse_mode
        self.assertEqual([c[0] for c in calls], ['sendMessage', 'sendMessage', 'sendDice', 'sendPhoto'])
        self.assertNotIn('parse_mode', calls[1][1])
        self.assertIn('Иван', calls[1][1]['text'])
        self.assertEqual(calls[2][1]['emoji'], '🎯')
        self.assertEqual(calls[3][1]['photo'], 'photo_123')

        with self.assertRaises(ValueError):
            compile_bot({'scenarios': [{'id': 'bad', 'text': 'x', 'trigger': {'type': 'regex', 'value': '[unclosed'}}], 'buttons': []})

    def test_inline_submenu_callbacks_and_fsm(self):
        calls = []

        def request(token, method, payload):
            calls.append((method, dict(payload)))
            return {'message_id': 55}

        bot = {
            'fsmFlows': [{
                'id': 'lead',
                'name': 'Заявка',
                'steps': [
                    {'id': 's1', 'prompt': 'Как вас зовут?', 'type': 'text', 'varName': 'client'},
                    {'id': 's2', 'prompt': 'Ваш телефон?', 'type': 'phone', 'varName': 'phone'},
                ],
                'summaryTemplate': 'Заявка принята: {client}, {phone}',
            }],
            'scenarios': [
                {
                    'id': 'menu',
                    'name': 'Меню',
                    'text': 'Главное меню',
                    'trigger': {'type': 'command', 'value': '/menu'},
                    'inlineButtons': [
                        {
                            'id': 'sub1',
                            'label': 'Каталог',
                            'action': 'submenu',
                            'text': 'Выберите товар:',
                            'toast': 'Открыто',
                            'submenu': [
                                {'id': 'd1', 'label': 'Бросок', 'action': 'dice', 'diceEmoji': '🏀'},
                                {'id': 'bk', 'label': 'Назад', 'action': 'back'},
                            ],
                        }
                    ],
                },
                {'id': 'form', 'name': 'Запись', 'text': '', 'fsmFlowId': 'lead', 'trigger': {'type': 'command', 'value': '/lead'}},
            ],
            'buttons': [],
        }
        buttons, triggers, _, callbacks, fsm = compile_bot_full(bot)
        self.assertIn('cb:0:0', callbacks)
        self.assertIn('cb:0:0s:0', callbacks)
        self.assertIn('cb:0:0s:1', callbacks)

        r = Runtime(request)
        stop = threading.Event()
        kb = {'keyboard': [], 'resize_keyboard': True}
        r.handle_update('t', {'update_id': 1, 'callback_query': {'id': 'cq1', 'from': {'id': 9, 'first_name': 'Оля'}, 'message': {'message_id': 55, 'chat': {'id': 9}}, 'data': 'cb:0:0'}}, buttons, triggers, kb, stop, callbacks, fsm)
        r.handle_update('t', {'update_id': 2, 'callback_query': {'id': 'cq2', 'from': {'id': 9, 'first_name': 'Оля'}, 'message': {'message_id': 55, 'chat': {'id': 9}}, 'data': 'cb:0:0s:0'}}, buttons, triggers, kb, stop, callbacks, fsm)
        r.handle_update('t', {'update_id': 3, 'callback_query': {'id': 'cq3', 'from': {'id': 9, 'first_name': 'Оля'}, 'message': {'message_id': 55, 'chat': {'id': 9}}, 'data': 'cb:0:0s:1'}}, buttons, triggers, kb, stop, callbacks, fsm)

        methods = [m for m, _ in calls]
        self.assertEqual(methods, ['answerCallbackQuery', 'editMessageText', 'answerCallbackQuery', 'sendDice', 'answerCallbackQuery', 'editMessageReplyMarkup'])

        # FSM анкета с валидацией телефона и подстановкой
        calls.clear()
        for uid, msg_txt in enumerate(['/lead', 'Мария', '123', '+79991234567'], start=10):
            r.handle_update('t', {'update_id': uid, 'message': {'chat': {'id': 99}, 'from': {'id': 99, 'first_name': 'Мария'}, 'text': msg_txt}}, buttons, triggers, kb, stop, callbacks, fsm)
        sent_texts = [p['text'] for m, p in calls if m == 'sendMessage']
        self.assertEqual(sent_texts, ['Как вас зовут?', 'Ваш телефон?', 'Введите корректный номер телефона (или /cancel).', 'Заявка принята: Мария, +79991234567'])

    def test_android_py_full_import_and_export_roundtrip(self):
        fixture = Path(__file__).resolve().parents[1] / 'tools' / 'import-fixtures' / 'demo-bot-coffee.py'
        source = fixture.read_text(encoding='utf-8')
        res = import_android_py(source)
        bot = res['bot']
        compile_bot_full(bot)
        self.assertGreaterEqual(len(bot['scenarios']), 5)
        self.assertGreaterEqual(len(bot['buttons']), 2)
        self.assertTrue(any('get_today_schedule' in w for w in res['warnings']))
        py_out = export_android_py(bot)
        self.assertIn('@bot.message_handler', py_out)
        self.assertNotIn('123:ABC', py_out)
        reimported = import_android_py(py_out)
        compile_bot_full(reimported['bot'])

        anim_src = (
            '@bot.message_handler(commands=["spin"])\n'
            'def cmd_spin(msg):\n'
            '    play_animation(msg.chat.id, ["a", "b"])\n'
        )
        anim_bot = import_android_py(anim_src)['bot']
        self.assertEqual(anim_bot['scenarios'][0]['animation']['interval'], 200)
        self.assertIn('0.2', export_android_py(anim_bot))

    def test_disk_store_backup_rotation_and_multibot(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            store = BotDiskStore(tmp)
            bot = {'format': 'botcontrol', 'version': 1, 'name': 'DiskBot', 'token': 'must-not-save', 'scenarios': [{'id': '1', 'name': 'S', 'text': 'Hi', 'trigger': {'type': 'command', 'value': '/hi'}}], 'buttons': []}
            for _ in range(13):
                store.save_bot('alpha', bot)
            baks = list((tmp / 'bots' / 'backups').glob('alpha_*.bc'))
            self.assertLessEqual(len(baks), BotDiskStore.MAX_BACKUPS)
            saved_raw = (tmp / 'bots' / 'alpha.bc').read_text(encoding='utf-8')
            self.assertNotIn('must-not-save', saved_raw)
            self.assertEqual(len(store.list_bots()), 1)

            mgr = MultiBotManager(Runtime())
            st = mgr.statuses()
            self.assertIn('default', st)
            self.assertTrue(store.delete_bot('alpha'))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_shared_mock_telegram_contract_end_to_end(self):
        mock_dir = Path(__file__).resolve().parents[1] / 'tools' / 'shared-telegram-mock'
        sys.path.insert(0, str(mock_dir))
        try:
            from mock_telegram_server import MockTelegramState, start_mock_server
            contract = json.loads((mock_dir / 'contract_updates.json').read_text(encoding='utf-8'))
            state = MockTelegramState(expected_token='999:MOCKTOKEN')
            state.enqueue_updates(contract['getUpdatesResponse']['result'])
            srv, _, _ = start_mock_server(state)
            try:
                api_base = f'http://127.0.0.1:{srv.server_port}'
                bot = {
                    'scenarios': [
                        {'id': 's1', 'name': 'Start', 'text': 'Привет, {user}!', 'trigger': {'type': 'command', 'value': '/start'}, 'inlineButtons': [{'id': 'i1', 'label': 'Детали', 'action': 'text', 'text': 'Открыты детали', 'toast': 'OK'}]},
                        {'id': 's2', 'name': 'Help', 'text': 'Помощь здесь', 'trigger': {'type': 'command', 'value': '/help'}},
                        {'id': 's3', 'name': 'Word', 'text': 'Нашёл кот', 'trigger': {'type': 'contains', 'value': 'кот'}},
                        {'id': 's4', 'name': 'Order', 'text': 'Заказ принят', 'trigger': {'type': 'regex', 'value': r'^заказ\s+\d+$'}},
                    ],
                    'buttons': [],
                }
                rt = Runtime(api_base=api_base)
                rt.start('999:MOCKTOKEN', bot)
                deadline = time.time() + 5
                while time.time() < deadline:
                    sent = [c for c in state.calls if c['method'] == 'sendMessage']
                    cbs = [c for c in state.calls if c['method'] == 'answerCallbackQuery']
                    if len(sent) >= 4 and len(cbs) >= 1:
                        break
                    time.sleep(0.05)
                rt.stop()
                rt.thread.join(3)
                sent_texts = [c['payload']['text'] for c in state.calls if c['method'] == 'sendMessage']
                self.assertIn('Привет, Алиса!', sent_texts)
                self.assertIn('Помощь здесь', sent_texts)
                self.assertIn('Заказ принят', sent_texts)
                self.assertIn('Открыты детали', sent_texts)
                # «скот и стадо» не должно сработать на «кот»
                self.assertNotIn('Нашёл кот', sent_texts)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            if str(mock_dir) in sys.path:
                sys.path.remove(str(mock_dir))

    def test_diagnostics_and_localhost_post(self):
        srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=3)
            conn.request('GET', '/api/diagnostics', headers={'Host': f'localhost:{srv.server_port}'})
            resp = conn.getresponse()
            body = json.loads(resp.read())
            conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(body['app'], 'BotControl Desktop')
            # POST от localhost:port теперь также принимается
            conn2 = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=3)
            conn2.request('POST', '/api/stop', '{}', headers={
                'Host': f'localhost:{srv.server_port}',
                'Origin': f'http://localhost:{srv.server_port}',
                'Content-Type': 'application/json',
            })
            self.assertEqual(conn2.getresponse().status, 200)
            conn2.close()
        finally:
            srv.shutdown()
            srv.server_close()
            th.join()


if __name__ == '__main__': unittest.main()
