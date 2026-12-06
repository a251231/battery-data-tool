import hashlib
import io
import json
from pathlib import Path
from email.parser import BytesParser
from email import policy
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch
import uuid
import zipfile
from feedback_package import clean_error, create_package, FeedbackError, RECIPIENT
from feedback_sender import multipart, send_feedback, ActivationRequired, SendUnconfirmed, REFERER, TRANSPORT
from neware_app import ExtractorApp
from test_app_preferences import cancel_callbacks


def fixture(root):
    entries=[]
    for i,status in enumerate(('error','success','error')):
        folder=root/str(i);folder.mkdir()
        path=folder/'same.cex';path.write_bytes(f'input {i}'.encode())
        entries.append({'index':i,'source':str(path),'status':status,'error':f'Cannot parse {path}'})
    return {'entries':entries,'run_directory':str(root/'out'),'success':1,'failed':2}


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.manifest=fixture(self.root)
    def tearDown(self):self.temp.cleanup()

    def test_zip_contains_only_checked_failed_files_with_unique_names(self):
        package=create_package(self.manifest,[0,2],reply_to='reply@example.com',note='sample note')
        with zipfile.ZipFile(package['path']) as archive:
            report=json.loads(archive.read('反馈信息.json'))
            self.assertEqual(len(report['files']),2)
            self.assertEqual(report['recipient'],RECIPIENT)
            for i,entry in zip((0,2),report['files']):
                content=f'input {i}'.encode()
                self.assertEqual(archive.read(entry['archive_path']),content)
                self.assertEqual(entry['sha256'],hashlib.sha256(content).hexdigest())
            self.assertNotIn(str(self.root),archive.read('反馈信息.json').decode())
        for i,e in enumerate(self.manifest['entries']):self.assertEqual(Path(e['source']).read_bytes(),f'input {i}'.encode())
        package=create_package(self.manifest,[2])
        with zipfile.ZipFile(package['path']) as z:self.assertEqual(len(json.loads(z.read('反馈信息.json'))['files']),1)

    def test_missing_and_cancelled_files_never_leave_incomplete_zip(self):
        Path(self.manifest['entries'][0]['source']).unlink()
        with self.assertRaises(FeedbackError):create_package(self.manifest,[0,2])
        self.assertEqual(list((self.root/'out/失败反馈').iterdir()),[])
        stop=threading.Event();stop.set()
        with self.assertRaises(FeedbackError):create_package(self.manifest,[2],cancel=stop)
        with self.assertRaises(FeedbackError):create_package(self.manifest,[1])
        with self.assertRaises(FeedbackError):create_package(self.manifest,[])
        with self.assertRaises(FeedbackError):create_package(self.manifest,[2],reply_to='x\r\nBcc:a@x.test')

    def test_network_requires_consent_and_size_and_hash_checks(self):
        package=create_package(self.manifest,[0])
        with patch('feedback_sender.build_opener') as network:
            with self.assertRaises(FeedbackError):send_feedback(package)
            with patch('feedback_sender.MAX_ATTACHMENT_BYTES',1),self.assertRaises(FeedbackError):send_feedback(package,consent=True)
            Path(package['path']).write_bytes(b'changed')
            with self.assertRaises(FeedbackError):send_feedback(package,consent=True)
            network.assert_not_called()

    def test_provider_acceptance_activation_and_ambiguous_responses(self):
        package=create_package(self.manifest,[2],reply_to='reply@example.com')
        with patch('feedback_sender.build_opener') as factory:
            factory.return_value.open.return_value=io.BytesIO(json.dumps({'success':'true','message':'Success'}).encode())
            receipt=send_feedback(package,consent=True)
            self.assertEqual(receipt['status'],'accepted')
            request=factory.return_value.open.call_args.args[0]
            self.assertEqual(RECIPIENT,'2315379890@qq.com')
            self.assertEqual(request.full_url,'https://formsubmit.co/'+RECIPIENT)
            self.assertEqual(request.get_header('Referer'),'https://github.com/a251231/battery-data-tool')
            self.assertEqual(REFERER,'https://github.com/a251231/battery-data-tool')
            self.assertNotIn('/ajax/',request.full_url)
            message=BytesParser(policy=policy.default).parsebytes(
                ('Content-Type: '+request.get_header('Content-type')+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+request.data)
            attachments=[part for part in message.iter_parts() if part.get_filename()]
            self.assertEqual(len(attachments),1)
            self.assertEqual(attachments[0].get_content_type(),'application/zip')
            self.assertEqual(attachments[0].get_payload(decode=True),Path(package['path']).read_bytes())
            self.assertEqual(receipt['transport'],TRANSPORT)
            self.assertIn(Path(package['path']).read_bytes(),request.data)
            self.assertNotIn(str(self.root).encode(),request.data)
            self.assertIn(b'reply@example.com',request.data)
        for response,error in [({'success':True,'message':'Please activate your email'},ActivationRequired),
                               ({'success':False},FeedbackError),([],SendUnconfirmed)]:
            with patch('feedback_sender.build_opener') as factory:
                factory.return_value.open.return_value=io.BytesIO(json.dumps(response).encode())
                with self.assertRaises(error):send_feedback(package,consent=True)

    def test_standard_upload_page_requires_visible_success_and_handles_activation(self):
        package=create_package(self.manifest,[2])
        accepted=b'<html><h1>Thanks!</h1><p>The form was submitted successfully. Return to original site: <a href="https://github.com/a251231/battery-data-tool">GitHub</a></p></html>'
        rejected=[b'<h1>Thanks!</h1>',b'<h1>Error</h1><p>Try again</p>',
                  b'<script><h1>Thanks!</h1><p>The form was submitted successfully.</p></script>',
                  b'<h1>Thanks!</h1><p>The form was NOT submitted successfully.</p>']
        for raw in [accepted,*rejected]:
            with patch('feedback_sender.build_opener') as factory:
                factory.return_value.open.return_value=io.BytesIO(raw)
                if raw==accepted:self.assertEqual(send_feedback(package,consent=True)['status'],'accepted')
                else:
                    with self.assertRaises(SendUnconfirmed):send_feedback(package,consent=True)
        with patch('feedback_sender.build_opener') as factory:
            factory.return_value.open.return_value=io.BytesIO(b'<h1>Almost There</h1><p>Please activate your form.</p>')
            with self.assertRaises(ActivationRequired):send_feedback(package,consent=True)

    def test_clean_error_preserves_chinese_reasons_masks_unc_and_sanitizes_omitted_tail(self):
        cases=[
            (r'无法读取 C:\Users\alice\data\sample.cex：文件头损坏','无法读取 [本地路径]：文件头损坏'),
            (r'读取 D:\实验 数据\电池 01\sample 1.cex，第 3 圈异常（电压越界）','读取 [本地路径]，第 3 圈异常（电压越界）'),
            (r'打开 C:\Users\alice\a.cex 失败，权限不足','打开 [本地路径] 失败，权限不足'),
            (r'Cannot parse C:\Users\alice\a.cex: invalid header','Cannot parse [本地路径]: invalid header'),
            ("OSError: [Errno 2] No such file: 'C:\\Users\\alice\\my folder\\a.cex'","OSError: [Errno 2] No such file: '[本地路径]'"),
            (r'无法访问 \\fileserver\share\lab\sample.cex：拒绝访问','无法访问 [本地路径]：拒绝访问'),
            (r'读取 \\192.168.1.10\my share\sub dir\a.ndax 失败，连接超时','读取 [本地路径] 失败，连接超时'),
            ('详见 https://github.com/a251231/battery-data-tool/releases','详见 https://github.com/a251231/battery-data-tool/releases'),
        ]
        for raw,expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(clean_error(raw,{}),expected)

        raw_tail_error=r'读取 C:\Users\secret\tail.cex（以及 \\srv\share\ref.cex）：第 3 圈累计容量无效'
        self.manifest['entries'][1].pop('error',None)
        self.manifest['entries'][1]['tail_cycle_omitted']=True
        self.manifest['entries'][1]['omitted_tail']={'cycle':3,'error':raw_tail_error}
        source=Path(self.manifest['entries'][1]['source'])
        unnormalized=source.parent/'..' /source.parent.name/source.name
        self.manifest['entries'][1]['source']=str(unnormalized)
        self.manifest['land_modes']={str(source.resolve()).casefold():'charge'}

        package=create_package(self.manifest,[1])
        # Original manifest must never be mutated in place.
        self.assertEqual(self.manifest['entries'][1]['omitted_tail']['error'],raw_tail_error)
        with zipfile.ZipFile(package['path']) as archive:
            info=json.loads(archive.read('反馈信息.json'))['files'][0]
            self.assertEqual(info['statistics_mode'],'charge')
            self.assertNotIn(r'C:\Users\secret',info['omitted_tail']['error'])
            self.assertNotIn(r'\\srv\share',info['omitted_tail']['error'])
            self.assertIn('第 3 圈累计容量无效',info['omitted_tail']['error'])
            self.assertIn('第 3 圈累计容量无效',info['error'])

        # Also remains compatible with non-resolved keys in land_modes.
        self.manifest['land_modes']={str(unnormalized).casefold():'discharge'}
        package=create_package(self.manifest,[1])
        with zipfile.ZipFile(package['path']) as archive:
            info=json.loads(archive.read('反馈信息.json'))['files'][0]
            self.assertEqual(info['statistics_mode'],'discharge')

    def test_multipart_rejects_header_injection_and_avoids_boundary_collision(self):
        for bad_key in ('bad"name','bad\rname','bad\nname',''):
            with self.subTest(key=bad_key),self.assertRaises(FeedbackError):
                multipart({bad_key:'v'},'a.zip',b'zip')
        for bad_name in ('a"b.zip','a\rb.zip','a\nb.zip','中文.zip',''):
            with self.subTest(filename=bad_name),self.assertRaises(FeedbackError):
                multipart({'k':'v'},bad_name,b'zip')
        first=uuid.UUID(int=1);second=uuid.UUID(int=2)
        payload=b'prefix BatteryFeedback'+first.hex.encode('ascii')+b' suffix'
        with patch('feedback_sender.uuid.uuid4',side_effect=[first,second]):
            body,content_type=multipart({'note':'hello'},'feedback.zip',payload)
        self.assertIn(second.hex,content_type)
        self.assertNotIn(first.hex,content_type)
        message=BytesParser(policy=policy.default).parsebytes(
            ('Content-Type: '+content_type+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+body)
        attachments=[part for part in message.iter_parts() if part.get_filename()]
        self.assertEqual(len(attachments),1)
        self.assertEqual(attachments[0].get_payload(decode=True),payload)


class FeedbackUiTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.base=Path(self.temp.name)
        self.root=tk.Tk();self.root.withdraw();self.errors=[]
        self.root.report_callback_exception=lambda kind,value,tb:self.errors.append(str(value))
        self.app=ExtractorApp(self.root,settings_path=self.base/'settings.json');self.root.update_idletasks()
        self.manifest=fixture(self.base)
    def tearDown(self):
        cancel_callbacks(self.root);self.root.destroy();self.temp.cleanup();self.assertEqual(self.errors,[])

    def dialog(self):
        self.app.last_manifest=self.manifest;self.app.update_actions()
        self.assertEqual(str(self.app.feedback_button['state']),'normal')
        return self.app.feedback_failed()

    def wait(self,dialog):
        end=time.monotonic()+10
        while dialog.busy and time.monotonic()<end:self.root.update();time.sleep(.01)
        self.assertFalse(dialog.busy)

    def test_open_and_close_never_send_and_both_pages_offer_feedback(self):
        with patch('feedback_ui.send_feedback') as send:
            dialog=self.dialog();self.assertEqual(dialog.tree.selection(),('0','2'))
            timer=dialog.poll_id;dialog.close();send.assert_not_called()
            self.assertNotIn(timer,self.root.tk.call('after','info'))
            panel=self.app.text_panel;panel.manifest=self.manifest;panel.set_busy(False)
            self.assertEqual(str(panel.feedback_button['state']),'normal')
            panel.feedback_failed().close();send.assert_not_called()
        self.assertFalse((self.base/'out/失败反馈').exists())

    def test_explicit_consent_selects_only_failed_file_and_prevents_double_send(self):
        dialog=self.dialog();dialog.tree.selection_set('2')
        def accept(package,**kwargs):
            self.assertTrue(kwargs['consent']);time.sleep(.1)
            return {'feedback_id':package['id'],'status':'accepted','recipient':RECIPIENT,'transport':TRANSPORT}
        with patch('feedback_ui.send_feedback',side_effect=accept) as send:
            dialog.send_button.invoke();dialog.send();self.app.close()
            self.assertTrue(self.root.winfo_exists());self.wait(dialog)
            dialog.send();send.assert_called_once()
        self.assertIn('服务已接收',dialog.status.get());self.assertEqual(dialog.tree.set('2','status'),'已提交')
        dialog.close();next_dialog=self.dialog();self.assertEqual(next_dialog.tree.selection(),('0',))
        next_dialog.close()

    def test_old_text_only_receipt_does_not_hide_files_needing_attachment_retry(self):
        self.manifest['feedback_receipts']=[{'status':'accepted','indices':[0,2],'provider':'FormSubmit'}]
        with patch('feedback_ui.send_feedback') as send:
            dialog=self.dialog()
            self.assertEqual(dialog.tree.selection(),('0','2'))
            dialog.close();send.assert_not_called()

    def test_send_failure_keeps_package_without_success_or_receipt(self):
        dialog=self.dialog()
        with patch('feedback_ui.send_feedback',side_effect=SendUnconfirmed('发送结果未确认')):
            dialog.send();self.wait(dialog)
        self.assertIsNone(dialog.receipt);self.assertIn('未确认',dialog.status.get())
        self.assertTrue(Path(dialog.package['path']).is_file())
        self.assertFalse(self.manifest.get('feedback_receipts'))
        dialog.close()

    def test_missing_original_shows_copied_file_size_instead_of_missing_notice(self):
        copied_dir=self.base/'out'/'提取失败文件';copied_dir.mkdir(parents=True)
        copy_path=copied_dir/'same.cex';copy_path.write_bytes(b'x'*20480)
        original0=Path(self.manifest['entries'][0]['source'])
        original2=Path(self.manifest['entries'][2]['source'])
        original0.unlink();original2.unlink()
        self.manifest['failed_file_copies']={'directory':str(copied_dir),'copied':[{'source':str(original0),'copy':str(copy_path)}]}
        dialog=self.dialog()
        size0=dialog.tree.set('0','size')
        size2=dialog.tree.set('2','size')
        self.assertIn('MB',size0)
        self.assertNotIn('原文件不在',size0)
        self.assertEqual(size2,'原文件不在')
        dialog.close()

    def test_cancel_during_packaging_sets_cancel_event_and_skips_upload(self):
        started=threading.Event()
        def slow_package(manifest,indices,*,reply_to='',note='',cancel=None,progress=None):
            started.set()
            deadline=time.monotonic()+5
            while not cancel.is_set() and time.monotonic()<deadline:
                time.sleep(.01)
            raise FeedbackError('已取消打包。')
        dialog=self.dialog()
        with patch('feedback_ui.create_package',side_effect=slow_package), \
             patch('feedback_ui.send_feedback') as send:
            dialog.send_button.invoke()
            self.assertTrue(started.wait(5))
            # Closing while busy must remain blocked.
            dialog.close()
            self.assertTrue(dialog.window.winfo_exists())
            dialog.cancel_button.invoke()
            self.assertTrue(dialog.cancel.is_set())
            self.wait(dialog)
            send.assert_not_called()
        self.assertIn('已取消打包',dialog.status.get())
        self.assertEqual(str(dialog.send_button['state']),'normal')
        dialog.close()


if __name__=='__main__':unittest.main()
