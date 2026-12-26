"""The PBX starts only with private listeners, unambiguous routing and unique secrets."""
import json
import os
import subprocess

import pytest

from conftest import CALLER, HOME_NUMBER, ROOT, VOICE


@pytest.fixture(name="config")
def broker_config(tmp_path, monkeypatch):
    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1',
                    '-nodes', '-days', '1', '-subj', '/CN=localhost', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
    monkeypatch.setenv('PBX_TOKEN_a', 'a' * 64)
    monkeypatch.setenv('PBX_TOKEN_b', 'b' * 64)
    return dict(bind='127.0.0.1', port=9443, audiosocket_port=9094, cert=str(cert), key=str(key),
                caller_id='00420123456789', instances={
                    'a': dict(allowed_callers=['+420777000111'], home_number='00420777000111'),
                    'b': dict(allowed_callers=['00420777000222'])})


def load(tmp_path, config):
    from pbx_config import load_config
    path = tmp_path / 'pbx.json'
    path.write_text(json.dumps(config))
    return load_config(path)


def test_odorik_routes_canonical_numbers_and_czech_domestic_only(tmp_path, config):
    pbx = load(tmp_path, config)
    for number in ['+420777000111', '420777000111', '00420777000111', '777000111']:
        assert pbx.matches(number) == ('a',)
    assert pbx.matches('420777000222') == ('b',)
    for number in ['421777000111', '000420777000111', '000111', '', 'private', '+420777000111x']:
        assert not pbx.matches(number)


def share_number(config):
    config['menu_voice'] = str(VOICE)
    a, b = config['instances'].values()
    a['menu_label'] = 'Vítek'
    b.update(menu_label='Ivet', home_number=HOME_NUMBER)
    b['allowed_callers'].append(HOME_NUMBER)
    config['instances'] = {'b': b, 'a': a}  # JSON order must not decide the keys


def test_shared_routes_keep_independent_homes_and_stable_order(tmp_path, config):
    share_number(config)
    pbx = load(tmp_path, config)
    for caller in [CALLER, '+' + CALLER, HOME_NUMBER, '777000111']:
        assert pbx.matches(caller) == ('a', 'b')
    assert pbx.matches('777000222') == ('b',)
    assert not pbx.matches('+777000111') and not pbx.matches('421777000111')
    assert pbx.homes == {'a': HOME_NUMBER, 'b': HOME_NUMBER}


@pytest.mark.parametrize('bad', ['', '  Ivet', 'Ivet ', 'Ivet  B', 'Ivet-1', 'A\nB', 'a' * 41, 'VÍTEK', None, 1])
def test_overlapping_callers_need_distinct_speakable_labels(tmp_path, config, bad):
    share_number(config)
    config['instances']['b']['menu_label'] = bad
    with pytest.raises(ValueError):
        load(tmp_path, config)


def test_overlap_requires_labels_and_a_local_voice(tmp_path, config):
    share_number(config)
    for bad in [None, '', 'relative.onnx', 'https://example.invalid/voice.onnx']:
        with pytest.raises(ValueError):
            load(tmp_path, config | {'menu_voice': bad})
    del config['menu_voice']
    with pytest.raises(ValueError):
        load(tmp_path, config)
    config['menu_voice'] = str(VOICE)
    del config['instances']['a']['menu_label']
    with pytest.raises(ValueError):
        load(tmp_path, config)


@pytest.mark.parametrize('domestic_first', [True, False])
def test_domestic_alias_cannot_be_a_separate_route(tmp_path, config, domestic_first):
    share_number(config)
    name = 'a' if domestic_first else 'b'
    config['instances'][name]['allowed_callers'] = ['777000111']
    del config['instances'][name]['home_number']
    with pytest.raises(ValueError):
        load(tmp_path, config)


def test_menu_has_at_most_nine_choices_per_number(tmp_path, config, monkeypatch):
    share_number(config)
    for name in 'cdefghij':
        monkeypatch.setenv('PBX_TOKEN_' + name, f'{ord(name):064x}')
        config['instances'][name] = dict(allowed_callers=[CALLER], menu_label=name)
    with pytest.raises(ValueError):
        load(tmp_path, config)
    config['instances']['j']['allowed_callers'] = ['420777000333']
    assert load(tmp_path, config).matches(CALLER) == tuple('abcdefghi')


@pytest.mark.parametrize('bad', [dict(bind='0.0.0.0'), dict(bind='8.8.8.8'), dict(port=0),
                                dict(unknown=True), dict(caller_id='123\nChannel: SIP/evil')])
def test_unsafe_server_config_rejected(tmp_path, config, bad):
    with pytest.raises(ValueError):
        load(tmp_path, config | bad)


@pytest.mark.parametrize('bad', [dict(allowed_callers=['00420777000222', '+420777000222']), dict(allowed_callers=['777000111']),
                                dict(allowed_callers=[]), dict(allowed_callers='1234'), dict(home_number='00420777000111'),
                                dict(home_number='00420777000222\n'), dict(token='unsafe')])
def test_ambiguous_routes_or_unauthorized_home_rejected(tmp_path, config, bad):
    config['instances']['b'].update(bad)
    with pytest.raises(ValueError):
        load(tmp_path, config)


@pytest.mark.parametrize('token', ['', 'short', 'a' * 64])
def test_missing_weak_or_reused_secret_rejected(tmp_path, config, monkeypatch, token):
    monkeypatch.setenv('PBX_TOKEN_b', token)
    with pytest.raises(ValueError):
        load(tmp_path, config)


def test_shared_render_uses_private_media_and_signalling_and_separate_loopback(tmp_path):
    (tmp_path / '.env').write_text('SIP_SERVER=sip.odorik.cz\nSIP_USER=test\nSIP_PASSWORD=placeholder\n')
    command = [str(ROOT / 'install-asterisk.sh'), '--render-only', '--shared', '--name', 'test-pbx',
               '--audiosocket-port', '9094', '--sip-port', '5071', '--rtp-range', '16202-16402']
    for ip in [[], ['--bind-ip', '0.0.0.0'], ['--bind-ip', '1.2.3.4']]:
        assert subprocess.run(command + ip, env={**os.environ, 'HERMES_HOME': str(tmp_path)},
                              capture_output=True).returncode != 0
    subprocess.run(command + ['--bind-ip', '10.1.0.2'], env={**os.environ, 'HERMES_HOME': str(tmp_path)}, check=True)
    conf = tmp_path / 'phone' / 'asterisk'
    sip = (conf / 'pjsip.conf').read_text()
    assert 'bind=10.1.0.2:5071' in sip and 'media_address=10.1.0.2' in sip and 'bind_rtp_to_media_address=yes' in sip
    assert 'match=81.31.45.0/24' in sip and 'allow_transfer=no' in sip
    plan = (conf / 'extensions.conf').read_text()
    assert plan.count('127.0.0.1:9094') == 2 and 'LEN(${CALLERID(num)})' in plan
