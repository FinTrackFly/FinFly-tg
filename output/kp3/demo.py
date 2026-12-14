"""Из корня FinFly-tg выполните .venv/bin/python output/kp3/demo.py."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import os
import subprocess
import sys

archive = Path(__file__).with_name("32_МухиДрозофилы_код.zip")
if sha256(archive.read_bytes()).hexdigest() != "6f8ae2f77984aedecdabc8ad4231d44d1bb71c37e2fc645944adfd41a29dbd1a":
    sys.exit("Архив с демонстрацией изменён. Проверьте копию.")
with TemporaryDirectory() as work:
    with ZipFile(archive) as project:
        project.extractall(work)
    env = dict(os.environ, PYTHONPATH=str(Path(work) / "src"))
    subprocess.run([sys.executable, "demo.py"], cwd=work, env=env, check=True)
