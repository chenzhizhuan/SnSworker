"""
回归测试：beat 角色不得使用 --pidfile。

背景（2026-12-28 线上事故）：
    gpu-134 的 snsworker-beat-1 自 2026-11-02 起持续崩溃重启（累计 1.3 万次），
    定时任务全部停摆。根因是 docker-entrypoint.sh 的 beat 分支传了
    ``--pidfile=/tmp/celerybeat.pid``：

      * beat 是容器内唯一进程，PID 恒为 1；
      * 非正常退出（docker restart / SIGKILL）会残留该 pidfile；
      * 容器 restart 不清理可写层，下次启动 celery 读到 pid=1，
        而 PID 1 必然存在（就是它自己），于是判定「已有实例在跑」并立即退出；
      * 退出又留下 pidfile → 自锁死循环，只能人工删文件才能恢复。

    单进程容器里 pidfile 没有任何收益（编排器已保证单实例），故移除。

本测试直接执行 entrypoint 的 beat 分支，用 celery 桩捕获真实 argv，
断言的是「celery 实际收到什么参数」这一行为，而非脚本文本。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

DJANGO_DIR = Path(__file__).resolve().parents[2]
ENTRYPOINT = DJANGO_DIR / 'docker-entrypoint.sh'

CELERY_SHIM = '#!/usr/bin/env bash\nprintf \'%s\\n\' "$@"\n'


def _find_bash():
    # Windows 上 system32\bash.EXE 是 WSL 入口，无发行版时直接失败，
    # 必须优先 Git bash；POSIX 平台用 PATH 上的 bash。
    if os.name == 'nt':
        for candidate in (
            r'C:\Program Files\Git\bin\bash.exe',
            r'C:\Program Files\Git\usr\bin\bash.exe',
        ):
            if Path(candidate).exists():
                return candidate
        return None
    return shutil.which('bash')


def _to_bash_path(path: Path) -> str:
    """Git bash 只认 POSIX 路径；Linux/macOS 原样返回。"""
    text = str(path)
    if os.name != 'nt':
        return text
    drive, rest = os.path.splitdrive(text)
    if drive:
        return '/' + drive[0].lower() + rest.replace('\\', '/')
    return text.replace('\\', '/')


class TestBeatEntrypoint(unittest.TestCase):
    """beat 分支交给 celery 的真实参数。"""

    def setUp(self):
        self.bash = _find_bash()
        if not self.bash:
            self.skipTest('bash 不可用，无法执行 entrypoint')
        self.assertTrue(ENTRYPOINT.exists(), f'entrypoint 不存在: {ENTRYPOINT}')

    def _beat_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            shim = tmp_path / 'celery'
            shim.write_text(CELERY_SHIM, encoding='utf-8', newline='\n')
            shim.chmod(0o755)

            env = os.environ.copy()
            env['PATH'] = _to_bash_path(tmp_path) + os.pathsep + env.get('PATH', '')

            proc = subprocess.run(
                [self.bash, _to_bash_path(ENTRYPOINT), 'beat'],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                env=env,
                cwd=str(tmp_path),
                timeout=60,
            )
            self.assertEqual(
                proc.returncode, 0,
                f'entrypoint beat 分支执行失败: {proc.stderr}',
            )
            # entrypoint 自身的 echo 不是 celery 的 argv，剔除。
            return [
                line for line in proc.stdout.splitlines()
                if line.strip() and not line.startswith('[entrypoint]')
            ]

    def test_beat_does_not_pass_pidfile(self):
        """容器内 PID 恒为 1，残留 pidfile 会让 beat 每次重启都自锁退出。"""
        argv = self._beat_argv()
        offenders = [arg for arg in argv if arg.startswith('--pidfile')]
        self.assertEqual(
            offenders, [],
            'beat 分支仍在传 --pidfile，容器非正常重启后会自锁死循环: '
            f'{offenders}',
        )

    def test_beat_keeps_database_scheduler(self):
        """移除 pidfile 不得顺手丢掉 DatabaseScheduler。"""
        argv = self._beat_argv()
        self.assertIn('--scheduler', argv)
        self.assertIn('django_celery_beat.schedulers:DatabaseScheduler', argv)

    def test_beat_starts_celery_beat_for_tabtin(self):
        """仍然是 tabtin 应用的 beat 角色。"""
        argv = self._beat_argv()
        self.assertEqual(argv[:3], ['-A', 'tabtin', 'beat'])


class TestBeatEntrypointMount(unittest.TestCase):
    """web 部署形态必须让 beat 用仓库里的 entrypoint，而不是镜像里烘焙的旧副本。

    去掉 --pidfile 只是一行脚本改动；为它全量重建 django 镜像会把
    requirements.txt 的版本区间一次性解析到最新（线上镜像与依赖已稳定运行数周），
    引入与本修复无关的依赖漂移。故 beat 以只读 bind-mount 覆盖 entrypoint，
    与 community-assets/postgres-entrypoint.sh 的既有做法一致。
    """

    MOUNT_TARGET = '/app/apps/tabtin_django/docker-entrypoint.sh'

    def setUp(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest('PyYAML 不可用，无法解析 compose')
        self.compose_path = DJANGO_DIR.parents[1] / 'compose.web.yaml'
        self.assertTrue(self.compose_path.exists(), f'compose 不存在: {self.compose_path}')

    def _beat_volumes(self):
        import yaml

        class ComposeLoader(yaml.SafeLoader):
            """Compose 规范扩展标签：!override / !reset 取其原值即可。"""

        for tag in ('!override', '!reset'):
            ComposeLoader.add_constructor(
                tag, lambda loader, node: loader.construct_sequence(node)
                if isinstance(node, yaml.SequenceNode)
                else loader.construct_mapping(node)
                if isinstance(node, yaml.MappingNode)
                else loader.construct_scalar(node),
            )

        doc = yaml.load(self.compose_path.read_text(encoding='utf-8'), Loader=ComposeLoader)
        beat = doc['services']['beat']
        return beat.get('volumes') or []

    def test_beat_mounts_repo_entrypoint_readonly(self):
        volumes = self._beat_volumes()
        matching = [v for v in volumes if self.MOUNT_TARGET in str(v)]
        self.assertTrue(
            matching,
            'beat 未挂载仓库 entrypoint，容器仍会用镜像里带 --pidfile 的旧脚本: '
            f'{volumes}',
        )
        self.assertTrue(
            any(str(v).endswith(':ro') for v in matching),
            f'entrypoint 挂载必须只读，避免容器写回仓库: {matching}',
        )

    def test_beat_keeps_inherited_volumes(self):
        """YAML 合并不合并列表：覆盖 volumes 时不得丢掉密钥与对象存储卷。"""
        volumes = self._beat_volumes()
        joined = ' '.join(str(v) for v in volumes)
        self.assertIn('/run/snsworker-secrets', joined)
        self.assertIn('/var/lib/snsworker/objects', joined)


if __name__ == '__main__':
    unittest.main()
