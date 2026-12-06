import hashlib
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from app_update import (API_URL, MANIFEST_URL, RELEASES_URL, REPOSITORY, Release, UpdateError, parse_release,
    check_latest, download_release, prepare_update, install_update, allowed_url)
from app_preferences import Preferences
from neware_app import ExtractorApp
from test_app_preferences import cancel_callbacks


def fake_exe(payload=b'new'):
    header=bytearray(64);header[:2]=b'MZ';struct.pack_into('<I',header,60,64)
    return bytes(header)+b'PE\x00\x00\x64\x86'+payload


def release_metadata(content=fake_exe(),version='0.5.5'):
    name=f'BatteryDataTool-{version}-Windows-x64.exe'
    return {'tag_name':'v'+version,'draft':False,'prerelease':False,'assets':[{
        'name':name,'state':'uploaded','size':len(content),'digest':'sha256:'+hashlib.sha256(content).hexdigest(),
        'browser_download_url':f'https://github.com/{REPOSITORY}/releases/download/v{version}/{name}'}]}


class UpdateTests(unittest.TestCase):
    def test_release_version_checks_and_asset_identity(self):
        self.assertEqual(REPOSITORY,'a251231/battery-data-tool')
        self.assertEqual(RELEASES_URL,'https://github.com/a251231/battery-data-tool/releases')
        self.assertEqual(API_URL,'https://api.github.com/repos/a251231/battery-data-tool/releases/latest')
        self.assertEqual(MANIFEST_URL,'https://github.com/a251231/battery-data-tool/releases/latest/download/update.json')
        data=release_metadata();self.assertEqual(parse_release(data,'0.5.4').version,'0.5.5')
        self.assertIsNone(parse_release(data,'0.5.5'));self.assertIsNone(parse_release(data,'0.6.0'))
        for key,value in [('draft',True),('prerelease',True)]:
            changed=release_metadata();changed[key]=value;self.assertIsNone(parse_release(changed,'0.5.4'))
        for key,value in [('digest',''),('size',-1),('browser_download_url','https://evil.example/update.exe'),('name','source.zip')]:
            changed=release_metadata();changed['assets'][0][key]=value
            with self.subTest(key=key),self.assertRaises(UpdateError):parse_release(changed,'0.5.4')
        self.assertTrue(allowed_url(API_URL))
        self.assertTrue(allowed_url(MANIFEST_URL))
        self.assertTrue(allowed_url(f'https://github.com/{REPOSITORY}/releases/download/v0.5.5/BatteryDataTool-0.5.5-Windows-x64.exe'))
        self.assertTrue(allowed_url('https://objects.githubusercontent.com/github-production-release-asset-2e65be/123/456?sig=1'))
        self.assertFalse(allowed_url('http://github.com/'+REPOSITORY+'/releases/download/v1/a.exe'))
        self.assertFalse(allowed_url('https://github.com/attacker/repo/releases/download/a.exe'))
        self.assertFalse(allowed_url('https://user:secret@api.github.com/repos/'+REPOSITORY+'/releases/latest'))
        for traversal in (
            f'https://github.com/{REPOSITORY}/releases/download/../../attacker/repo/releases/download/v1/a.exe',
            f'https://api.github.com/repos/{REPOSITORY}/releases/../../../repos/attacker/repo/releases/latest',
            f'https://github.com/{REPOSITORY}/releases/download/v1/%2e%2e/%2e%2e/evil.exe',
            f'https://github.com/{REPOSITORY}/releases/download/v1/%2E%2E/evil.exe',
            f'https://github.com/{REPOSITORY}/releases/download/v1/.%2e/evil.exe',
            f'https://github.com/{REPOSITORY}/releases/download/v1/%252e%252e/evil.exe',
            f'https://github.com/{REPOSITORY}/releases/download/v1/..%2fevil.exe',
            f'https://github.com/{REPOSITORY}/releases/download/v1\\..\\evil.exe',
            'https://objects.githubusercontent.com/asset/../secret',
        ):
            with self.subTest(url=traversal):
                self.assertFalse(allowed_url(traversal))

    def test_no_release_and_network_failure_do_not_write_files(self):
        with patch('app_update.open_url',side_effect=HTTPError(API_URL,404,'none',{},None)):
            self.assertEqual(check_latest('0.5.4'),(None,'暂无已发布更新'))
        with patch('app_update.open_url',side_effect=HTTPError(API_URL,403,'rate limited',{},None)):
            with self.assertRaises(UpdateError):check_latest('0.5.4')
        with patch('app_update.open_url',return_value=io.BytesIO(json.dumps(release_metadata()).encode())):
            self.assertEqual(check_latest('0.5.4')[0].version,'0.5.5')
        with patch('app_update.open_url',side_effect=[HTTPError(MANIFEST_URL,404,'old release',{},None),io.BytesIO(json.dumps(release_metadata()).encode())]) as opened:
            self.assertEqual(check_latest('0.5.4')[0].version,'0.5.5')
            self.assertEqual([c.args[0] for c in opened.call_args_list],[MANIFEST_URL,API_URL])

    def test_verified_download_and_corrupt_download_are_not_interchangeable(self):
        content=fake_exe();release=parse_release(release_metadata(content),'0.5.4')
        with tempfile.TemporaryDirectory() as folder:
            with patch('app_update.open_url',return_value=io.BytesIO(content)):
                path=download_release(release,folder);self.assertEqual(path.read_bytes(),content)
            for broken in (content[:-1],content+b'x',content[:-1]+b'x'):
                with patch('app_update.open_url',return_value=io.BytesIO(broken)),self.assertRaises(UpdateError):download_release(release,folder)
                self.assertEqual(path.read_bytes(),content)
                self.assertFalse((Path(folder)/'update.part').exists())
            not_exe=b'x'*100;invalid=parse_release(release_metadata(not_exe),'0.5.4')
            with patch('app_update.open_url',return_value=io.BytesIO(not_exe)),self.assertRaises(UpdateError):download_release(invalid,folder)

    def test_install_changes_only_exe_keeps_backup_and_rolls_back_launch_failure(self):
        for fail in (False,True):
            with tempfile.TemporaryDirectory(prefix="更新 中文 ' & ") as folder:
                base=Path(folder);staged=base/'download'/'update.exe';staged.parent.mkdir()
                content=fake_exe();staged.write_bytes(content);target=base/'tool.exe';target.write_bytes(b'old')
                settings=base/'设置.json';settings.write_text('keep',encoding='utf-8')
                sample=base/'实验.cex';sample.write_bytes(b'original data')
                release=parse_release(release_metadata(content),'0.5.4')
                plan=prepare_update(release,staged,target,123)
                launched=[]
                def launch(path):
                    launched.append(path)
                    if fail:raise OSError('simulate failure')
                if fail:
                    with self.assertRaisesRegex(UpdateError,'恢复旧版'):install_update(plan,staged,'0.5.5',wait=lambda pid:None,launch=launch)
                    self.assertEqual(target.read_bytes(),b'old')
                else:
                    backup=install_update(plan,staged,'0.5.5',wait=lambda pid:None,launch=launch)
                    self.assertEqual(target.read_bytes(),content);self.assertEqual(backup.read_bytes(),b'old')
                self.assertEqual(launched,[target]);self.assertEqual(settings.read_text(encoding='utf-8'),'keep')
                self.assertEqual(sample.read_bytes(),b'original data')

    def test_stale_target_or_changed_staged_file_is_never_installed(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);staged=base/'update.exe';staged.write_bytes(fake_exe());target=base/'tool.exe';target.write_bytes(b'old')
            release=parse_release(release_metadata(),'0.5.4');plan=prepare_update(release,staged,target,123)
            target.write_bytes(b'user replacement')
            with self.assertRaises(UpdateError):install_update(plan,staged,'0.5.5',wait=lambda pid:None)
            self.assertEqual(target.read_bytes(),b'user replacement')
            staged.write_bytes(b'bad')
            with self.assertRaises(UpdateError):prepare_update(release,staged,target,123)

    def test_rollback_retries_transient_permission_error_and_reports_backup_on_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);staged=base/'download'/'update.exe';staged.parent.mkdir()
            content=fake_exe();staged.write_bytes(content);target=base/'tool.exe';target.write_bytes(b'old')
            release=parse_release(release_metadata(content),'0.5.4')
            plan=prepare_update(release,staged,target,123)
            real_replace=os.replace
            calls={'count':0}
            def flaky_replace(src,dst):
                calls['count']+=1
                if calls['count'] in (2,3):raise PermissionError('temporarily locked')
                return real_replace(src,dst)
            with patch('app_update.os.replace',side_effect=flaky_replace),patch('app_update.time.sleep') as slept:
                with self.assertRaisesRegex(UpdateError,'恢复旧版'):
                    install_update(plan,staged,'0.5.5',wait=lambda pid:None,launch=lambda path:(_ for _ in ()).throw(OSError('cannot start')))
            self.assertEqual(target.read_bytes(),b'old')
            self.assertEqual(slept.call_count,2)

        with tempfile.TemporaryDirectory() as folder:
            base=Path(folder);staged=base/'download'/'update.exe';staged.parent.mkdir()
            content=fake_exe();staged.write_bytes(content);target=base/'tool.exe';target.write_bytes(b'old')
            release=parse_release(release_metadata(content),'0.5.4')
            plan=prepare_update(release,staged,target,123)
            real_replace=os.replace
            calls={'count':0}
            def fail_rollback(src,dst):
                calls['count']+=1
                if calls['count']>=2:raise PermissionError('still locked')
                return real_replace(src,dst)
            with patch('app_update.os.replace',side_effect=fail_rollback),patch('app_update.time.sleep'):
                with self.assertRaises(UpdateError) as ctx:
                    install_update(plan,staged,'0.5.5',wait=lambda pid:None,launch=lambda path:(_ for _ in ()).throw(OSError('cannot start')))
            backups=list((base/'历史版本').rglob('tool.exe'))
            self.assertEqual(len(backups),1)
            self.assertEqual(backups[0].read_bytes(),b'old')
            self.assertIn(str(backups[0]),str(ctx.exception))

    def test_auto_check_setting_survives_folder_updates(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'settings.json';prefs=Preferences(path)
            self.assertTrue(prefs.get_flag('auto_update',True))
            prefs.remember(auto_update=False);prefs.remember(battery_output=folder)
            restored=Preferences(path);self.assertFalse(restored.get_flag('auto_update',True))
            self.assertEqual(restored.get('battery_output'),str(Path(folder).resolve()))


class UpdateUiTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.root=tk.Tk();self.root.withdraw();self.errors=[]
        self.root.report_callback_exception=lambda kind,value,tb:self.errors.append(str(value))
        self.app=ExtractorApp(self.root,settings_path=self.base/'settings.json');self.root.update_idletasks()

    def tearDown(self):
        try:
            if self.root.winfo_exists():
                cancel_callbacks(self.root);self.root.destroy()
        except tk.TclError:
            pass
        self.temp.cleanup();self.assertEqual(self.errors,[])

    def wait(self,updater):
        end=time.monotonic()+10
        while updater.working and time.monotonic()<end:
            self.root.update();time.sleep(.01)
        self.assertFalse(updater.working)

    def test_missing_and_tampered_staged_file_reset_state_and_allow_redownload(self):
        content=fake_exe()
        release=Release('0.5.5',f'https://github.com/{REPOSITORY}/releases/download/v0.5.5/BatteryDataTool-0.5.5-Windows-x64.exe',
                        hashlib.sha256(content).hexdigest(),len(content))
        updater=self.app.updater;updater.release=release

        missing_dir=self.base/'BatteryDataTool_update_missing';missing_dir.mkdir()
        updater.staged=missing_dir/'update.exe'
        updater.install()
        self.assertIsNone(updater.staged)
        self.assertFalse(missing_dir.exists())
        self.assertEqual(updater.button['text'],'重试更新')

        corrupt_dir=self.base/'BatteryDataTool_update_corrupt';corrupt_dir.mkdir()
        corrupt=corrupt_dir/'update.exe';corrupt.write_bytes(b'tampered')
        target=self.base/'tool.exe';target.write_bytes(b'old')
        updater.staged=corrupt
        with patch('update_ui.sys.executable',str(target)):
            updater.install()
        self.assertIsNone(updater.staged)
        self.assertFalse(corrupt_dir.exists())
        self.assertEqual(updater.button['text'],'重试更新')
        self.assertIn('下载文件已改变',updater.status.get())

        redownloaded=self.base/'fresh'/'update.exe';redownloaded.parent.mkdir();redownloaded.write_bytes(content)
        destroyed=[]
        with patch('update_ui.sys.frozen',True,create=True), \
             patch('update_ui.download_release',return_value=redownloaded) as dl, \
             patch('update_ui.prepare_update',return_value=self.base/'install.json') as prep, \
             patch('update_ui.launch_helper') as launch, \
             patch.object(self.root,'destroy',side_effect=lambda:destroyed.append(True)):
            updater.action()
            end=time.monotonic()+10
            while not destroyed and time.monotonic()<end:
                self.root.update();time.sleep(.01)
        dl.assert_called_once();prep.assert_called_once();launch.assert_called_once()
        self.assertEqual(destroyed,[True])

    def test_failed_download_cleans_temporary_directory(self):
        release=Release('0.5.5',f'https://github.com/{REPOSITORY}/releases/download/v0.5.5/BatteryDataTool-0.5.5-Windows-x64.exe',
                        '0'*64,100)
        updater=self.app.updater;updater.release=release
        created=[]
        def make_dir(prefix=''):
            path=self.base/(prefix+'test');path.mkdir();created.append(path);return str(path)
        with patch('update_ui.sys.frozen',True,create=True), \
             patch('update_ui.tempfile.mkdtemp',side_effect=make_dir), \
             patch('update_ui.download_release',side_effect=UpdateError('下载中断')):
            updater.action();self.wait(updater)
        self.assertEqual(len(created),1)
        self.assertFalse(created[0].exists())
        self.assertIsNone(updater.staged)
        self.assertEqual(updater.button['text'],'重试更新')


if __name__=='__main__':unittest.main()
