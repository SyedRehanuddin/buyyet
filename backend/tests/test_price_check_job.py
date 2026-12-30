"""What the GitHub job "Price checks" does with the site's answers. The real script runs, with made-up curl, sleep and date."""
import os
from pathlib import Path
import shutil
import subprocess
from textwrap import dedent

import pytest

# On Windows the bash that comes first can be the one of WSL, which may have no system in it. Git's own always works.
GIT = Path(os.environ.get('PROGRAMFILES', '')) / 'Git' / 'bin' / 'bash.exe'
BASH = (str(GIT) if GIT.exists() else None) if os.name == 'nt' else shutil.which('bash')
pytestmark = pytest.mark.skipif(BASH is None, reason='The job is a bash script')
JOB = Path(__file__).resolve().parents[2] / '.github' / 'workflows' / 'price-checks.yml'
SCRIPT = dedent(JOB.read_text(encoding='utf-8').split('run: |\n')[1])
MADE_UP = """
sleep() { :; }
date() { [ "$TZ $1" = 'Asia/Kolkata +%u%H' ] && echo "$DAY$HOUR"; }
curl() {
  case "$*" in
    *POST*) echo asked >> "$FOLDER/asked"; [ "$AWAKE" = yes ] || return 22; echo '{"status":"running"}' ;;
    *) echo x >> "$FOLDER/looked"; if [ "$(wc -l < "$FOLDER/looked")" -le "$BUSY" ]; then echo '{"status":"running"}'; else echo "$ANSWER"; fi ;;
  esac
}
"""


def job(folder, answer='{"status":"done","due":2,"checked":2,"failed":0,"stuck":0,"alerts_sent":0}', *, day=3, hour='18', by='schedule', awake=True, busy=1):
    for name in ('asked', 'looked'):
        (folder / name).unlink(missing_ok=True)
    done = subprocess.run([BASH, '-e', '-c', MADE_UP + SCRIPT], capture_output=True, text=True, timeout=60, env=os.environ | {
        'RUN': 'https://example.com', 'FOLDER': folder.as_posix(), 'GITHUB_EVENT_NAME': by, 'DAY': str(day), 'HOUR': hour,
        'ANSWER': answer, 'AWAKE': 'yes' if awake else 'no', 'BUSY': str(busy)})
    return done.returncode, done.stdout, (folder / 'asked').exists()


def test_a_good_run_and_a_site_that_never_wakes(tmp_path):
    code, said, asked = job(tmp_path)
    assert (code, asked) == (0, True) and '"status":"done"' in said
    assert job(tmp_path, awake=False)[0] != 0


@pytest.mark.parametrize('day, hour, by, asks', [
    (7, '02', 'schedule', True), (7, '03', 'schedule', False), (1, '05', 'schedule', False), (1, '06', 'schedule', True),
    (2, '03', 'schedule', True), (6, '04', 'schedule', True), (7, '04', 'workflow_dispatch', True)])
def test_a_late_run_lets_the_site_rest(tmp_path, day, hour, by, asks):
    code, said, asked = job(tmp_path, day=day, hour=hour, by=by)
    assert code == 0 and asked is asks and ('rests' in said) is not asks


STUCK = '{"status":"done","due":3,"checked":1,"failed":2,"stuck":2,"alerts_sent":0}'


@pytest.mark.parametrize('day, hour, by, code', [
    (3, '09', 'schedule', 0), (1, '12', 'schedule', 1), (3, '13', 'schedule', 1), (3, '15', 'schedule', 0), (1, '21', 'schedule', 0),
    (1, '00', 'schedule', 0), (3, '21', 'workflow_dispatch', 1)])
def test_products_that_stay_without_a_price_are_told_around_noon(tmp_path, day, hour, by, code):
    done, said, _ = job(tmp_path, STUCK, day=day, hour=hour, by=by)
    assert done == code and STUCK in said and ('over a day: 2.' in said) is bool(code)


def test_one_missed_check_is_not_told(tmp_path):
    assert job(tmp_path, STUCK.replace('"stuck":2', '"stuck":0'), hour='12')[0] == 0
    assert job(tmp_path, '{"status":"done","due":3,"checked":1,"failed":2}', hour='12')[0] == 0  # The site before this change.
    assert job(tmp_path, '{"status":"busy"}', hour='12')[0] == 0


def test_a_run_that_read_nothing_or_never_ends_fails_at_any_hour(tmp_path):
    assert job(tmp_path, '{"status":"failed","due":2,"checked":0,"failed":2,"stuck":0}')[0] == 1
    code, said, _ = job(tmp_path, busy=1000)
    assert code == 1 and 'took too long' in said
