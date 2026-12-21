from pathlib import Path
import os
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.name != 'posix' or not all(shutil.which(command) for command in ('bash', 'flock', 'envsubst')),
    reason='Nginx installer requires Linux shell tools',
)


def install_site(workspace, failure):
    installer = (ROOT / 'scripts/install_nginx.sh').read_text(encoding='utf-8')
    installer = installer.replace('/etc/nginx/', '$PWD/nginx/')
    assert '/etc/nginx' not in installer
    shell = '''
sudo() {
    case "$1" in
        nginx) echo check >> actions; [ "$FAILURE" != syntax ] ;;
        systemctl)
            echo reload >> actions
            if [ "$FAILURE" = reload ] && [ ! -f retried ]; then touch retried; return 42; fi ;;
        test|readlink|mktemp|tee|mv|cp|ln|rm)
            for arg in "${@:2}"; do
                case "$arg" in -*) ;; "$PWD/"*) ;; *) return 99 ;; esac
            done
            command "$@" ;;
        *) return 98 ;;
    esac
}
'''
    return subprocess.run(
        ['bash', '--noprofile', '--norc', '-c', shell + installer], cwd=workspace,
        env={'PATH': os.environ['PATH'], 'FAILURE': failure, 'PIXIV_SERVER_NAME': 'library.example.invalid',
             'PIXIV_SSL_CERTIFICATE': str(workspace / 'cert'), 'PIXIV_SSL_CERTIFICATE_KEY': str(workspace / 'key')},
        capture_output=True, text=True, encoding='utf-8', timeout=10,
    )


@pytest.mark.parametrize('existing', [False, True])
@pytest.mark.parametrize('failure', ['missing_key', 'syntax', 'reload', 'success'])
def test_nginx_installer_preserves_default_and_rolls_back_on_failure(tmp_path, existing, failure):
    site = tmp_path / 'nginx/sites-available/pixiv-novel-sync'
    active = tmp_path / 'nginx/sites-enabled/pixiv-novel-sync'
    site.parent.mkdir(parents=True)
    active.parent.mkdir(parents=True)
    default = active.with_name('default')
    default.write_text('default')
    if existing:
        site.write_text('previous')
        active.symlink_to(site)
    template = tmp_path / 'config/nginx/pixiv-novel-sync.conf'
    template.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / 'config/nginx/pixiv-novel-sync.conf', template)
    (tmp_path / 'cert').write_text('test certificate')
    if failure != 'missing_key':
        (tmp_path / 'key').write_text('test fixture')
    result = install_site(tmp_path, failure)
    actions = tmp_path / 'actions'
    assert default.read_text() == 'default'
    assert not list(site.parent.glob('*.new.*'))
    previous = list(site.parent.glob('*.previous.*'))
    assert [item.read_text() for item in previous] == (['previous'] if existing and failure != 'missing_key' else [])
    if failure == 'success':
        assert result.returncode == 0, result.stderr
        assert active.is_symlink() and active.resolve() == site
        text = site.read_text()
        assert 'server_name library.example.invalid;' in text and '$host' in text
        assert actions.read_text().splitlines() == ['check', 'reload']
    else:
        assert result.returncode != 0, result.stderr
        if existing:
            assert active.is_symlink() and active.resolve() == site
            assert site.read_text() == 'previous'
        else:
            assert not site.exists() and not active.is_symlink()
        if failure == 'missing_key':
            assert not actions.exists()
        elif failure == 'syntax':
            assert actions.read_text().splitlines() == ['check']
        else:
            assert result.returncode == 42
            assert actions.read_text().splitlines() == ['check', 'reload'] * 2
