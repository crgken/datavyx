import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from unittest.mock import MagicMock
from mcp_backend.errors import KnowledgeError
from scripts.mcp_retention import guard,legacy_not_mounted
from tests_mcp.support import test_settings
from scripts.mcp_backup_verify import wait_for_database
from neo4j.exceptions import ServiceUnavailable
from mcp_backend.domain import digest
from mcp_backend.neo4j_repository import Repository
from mcp_backend.retention_backup import restore_isolated


class RestoreTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.repo=Repository.__new__(Repository)
        self.repo.settings=SimpleNamespace(database='neo4j',mode='production',uri='bolt://127.0.0.1:17696')
        self.repo.driver=MagicMock()
        self.session=self.repo.driver.session.return_value.__enter__.return_value
        self.tx=self.session.begin_transaction.return_value.__enter__.return_value
        self.tx.run.return_value.single.return_value={'n':0}

    def snapshot(self,scope='full'):
        body={'scope':scope,'nodes':[],'edges':[],'datasets':[]}
        return {'body':body,'sha256':digest(body)}

    def test_extended_timeout_only_for_full_disposable_replay(self):
        restore_isolated(self.repo,self.snapshot())
        self.session.begin_transaction.assert_called_once_with(timeout=150,metadata=None)
        self.tx.commit.assert_called_once()
        restore_isolated(self.repo,self.snapshot('synthetic'))
        self.session.begin_transaction.assert_called_with(timeout=20,metadata=None)
        self.repo.transaction(lambda tx:None,metadata={'operation':'read'})
        self.session.begin_transaction.assert_called_with(timeout=20,metadata={'operation':'read'})

    def test_other_profiles_cannot_request_extended_budget(self):
        for port in (17693,17694,17695):
            self.repo.settings.uri=f'bolt://127.0.0.1:{port}'
            with self.assertRaises(KnowledgeError):
                self.repo.transaction(lambda tx:None,isolated_restore=True)
            with self.assertRaises(KnowledgeError):restore_isolated(self.repo,self.snapshot())
        self.repo.driver.session.assert_not_called()
        self.repo.settings.uri='bolt://127.0.0.1:17694'
        self.repo.settings.mode='test'
        restore_isolated(self.repo,self.snapshot())
        self.session.begin_transaction.assert_called_once_with(timeout=20,metadata=None)

    def test_occupied_target_still_fails_without_commit(self):
        self.tx.run.return_value.single.return_value={'n':1}
        with self.assertRaises(KnowledgeError) as error:restore_isolated(self.repo,self.snapshot())
        self.assertEqual(error.exception.code,'RESTORE_TARGET_NOT_EMPTY')
        self.tx.commit.assert_not_called()


class RetentionAdminTests(unittest.TestCase):
    def test_bolt_connectivity_does_not_replace_target_database_readiness(self):
        repo=SimpleNamespace(driver=MagicMock(),settings=SimpleNamespace(database='neo4j'))
        session=repo.driver.session.return_value.__enter__.return_value
        session.run.side_effect=[ServiceUnavailable('synthetic database is still starting'),MagicMock()]
        with patch('scripts.mcp_backup_verify.time.sleep'):wait_for_database(repo,attempts=2)
        self.assertEqual(session.run.call_count,2)
        self.assertEqual(repo.driver.verify_connectivity.call_count,2)

    def test_database_startup_deadline_is_explicit(self):
        repo=SimpleNamespace(driver=MagicMock(),settings=SimpleNamespace(database='neo4j'))
        repo.driver.session.return_value.__enter__.return_value.run.side_effect=ServiceUnavailable('synthetic startup failure')
        with patch('scripts.mcp_backup_verify.time.sleep'),self.assertRaises(KnowledgeError) as error:wait_for_database(repo,attempts=2)
        self.assertEqual(error.exception.code,'VERIFICATION_UNAVAILABLE')

    def test_management_requires_the_exact_root_authorization(self):
        with patch.dict('os.environ',{'ATLASAI_RETENTION_AUTHORIZED_COMMIT':'b'*40}):
            with self.assertRaises(KnowledgeError) as error:guard(test_settings(),'a'*40)
            self.assertEqual(error.exception.code,'PERMISSION_DENIED')

    def test_container_mount_inside_or_above_backup_blocks_historical_disposal(self):
        root=Path(__file__).resolve().parents[2]/'.mcp-artifacts'/'synthetic-backup-root'
        store=SimpleNamespace(_legacy=lambda name:root/name)
        target=root/'workspace-migration-20261026'
        for mount in (target,target/'restore-data',root):
            with self.subTest(mount=str(mount)),patch('scripts.mcp_retention.subprocess.check_output',
                side_effect=['container-1\n',json.dumps([{'Mounts':[{'Source':str(mount)}]}]).encode()]):
                with self.assertRaises(KnowledgeError) as error:legacy_not_mounted(store)
                self.assertEqual(error.exception.code,'LEGACY_BACKUP_IN_USE')
        with patch('scripts.mcp_retention.subprocess.check_output',side_effect=['container-1\n',
            json.dumps([{'Mounts':[{'Source':str(root.parent/'active-database')}]}]).encode()]):
            legacy_not_mounted(store)
