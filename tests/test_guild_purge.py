"""Purge des serveurs quittés face à leur retour, sur doubles en mémoire."""
import asyncio
import copy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cogs.commands import ConfigCommands
from cogs.tag_monitor import TagMonitor
from test_role_lifecycle import FakeGuild, FakeMember, FakeRole, interaction_for


GUILD = 1
OTHER = 2
OLD = {'tag_to_watch': 'OLD', 'role_ids': [7], 'enabled': True}
NEW = {'tag_to_watch': 'NEW', 'role_ids': [42], 'enabled': True}


class Role(FakeRole):
    name = 'reward'

    def __ge__(self, other):
        return self.position >= other.position


class Guild(FakeGuild):
    def __init__(self, guild_id):
        super().__init__(guild_id)
        self.owner_id = 500
        self.role = Role()
        self.me.top_role = Role(43, position=10)


class Gate:
    """Suspendre une opération du double à un point précis."""
    def __init__(self):
        self._reached = asyncio.Event()
        self._opened = asyncio.Event()

    async def cross(self):
        self._reached.set()
        await self._opened.wait()

    async def reached(self):
        await asyncio.wait_for(self._reached.wait(), 2)

    def open(self):
        self._opened.set()


class MemoryDB:
    """Contrat de DatabaseManager : écritures sérialisées, purge des sauvegardes."""
    def __init__(self):
        self.live = {}
        self.backups = []
        self.gates = {}
        self._write_lock = asyncio.Lock()

    async def _cross(self, *point):
        if point in self.gates:
            await self.gates[point].cross()

    async def get_all_guild_ids(self):
        stored = sorted(self.live)
        await self._cross('list')
        return stored

    async def get_guild_config(self, guild_id):
        data = self.live.get(guild_id)
        return dict(data['config']) if data else None

    async def set_guild_config(self, guild_id, config):
        async with self._write_lock:
            await self._cross('set', guild_id)
            self.live.setdefault(guild_id, {'stats': None})['config'] = dict(config)

    async def record_tag_stat(self, guild_id, tagged, checked):
        async with self._write_lock:
            self.live[guild_id]['stats'] = (tagged, checked)

    async def backup(self):
        async with self._write_lock:
            self.backups.append(copy.deepcopy(self.live))

    async def delete_guild_config(self, guild_id):
        async with self._write_lock:
            await self._cross('delete', guild_id)
            for data in [self.live, *self.backups]:
                data.pop(guild_id, None)


class GuildPurgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Vrai client et vrais cogs, sans .env, fichier de données ni connexion.
        path = Path(__file__).resolve().parents[1] / 'bot.py'
        spec = importlib.util.spec_from_file_location('guild_purge_test', path)
        self.module = importlib.util.module_from_spec(spec)
        self.db = MemoryDB()
        with patch('dotenv.load_dotenv'), patch('safe_logging.configure_logging'), \
                patch('database.DatabaseManager', return_value=self.db):
            spec.loader.exec_module(self.module)
        self.bot = self.module.bot
        self.bot.synced = True
        self.addAsyncCleanup(self.bot.close)
        self.monitor = TagMonitor(self.bot)
        self.commands = ConfigCommands(self.bot)
        self.use_monitor(self.monitor)

    def use_monitor(self, monitor):
        self.bot.get_cog = {'TagMonitor': monitor}.get

    def gate(self, *point):
        self.db.gates[point] = Gate()
        return self.db.gates[point]

    def join(self, guild_id=GUILD):
        guild = Guild(guild_id)
        self.bot._connection._add_guild(guild)
        return guild

    def leave(self, guild_id=GUILD):
        return self.bot._connection._guilds.pop(guild_id)

    async def store_old(self, *guild_ids):
        """Données d'un serveur, présentes en base, en cache et en sauvegarde."""
        for guild_id in guild_ids:
            await self.bot.set_guild_config(guild_id, OLD)
            await self.db.record_tag_stat(guild_id, 9, 9)
        await self.db.backup()

    async def configure(self, guild):
        interaction = interaction_for(guild)
        interaction.user = SimpleNamespace(id=guild.owner_id)
        await self.commands.config.callback(self.commands, interaction, 'NEW', '<@&42>')
        self.assertIn('embed', interaction.followup.send.await_args.kwargs)

    async def return_configured(self, guild_id=GUILD):
        """Retour du bot, /config, premier scan puis nouvelle sauvegarde."""
        guild = self.join(guild_id)
        guild.members.append(FakeMember(guild, tag='NEW'))
        await self.configure(guild)
        await self.db.record_tag_stat(guild_id, 1, 1)
        await self.db.backup()

    def assert_new_data_kept(self, guild_id=GUILD):
        expected = {'config': NEW, 'stats': (1, 1)}
        self.assertEqual(self.db.live.get(guild_id), expected)
        self.assertEqual(self.db.backups[-1].get(guild_id), expected)
        self.assertEqual(self.bot.config_cache.get(guild_id), NEW)

    def assert_purged(self, guild_id=GUILD):
        for data in [self.db.live, *self.db.backups, self.bot.config_cache]:
            self.assertNotIn(guild_id, data)

    async def ready(self):
        """Exécuter on_ready et rendre ses journaux ; une erreur avalée échoue."""
        with self.assertLogs('PickTag2GetRole', level='INFO') as captured:
            await self.module.on_ready()
        output = ' '.join(captured.output)
        self.assertNotIn('reconciliation failed', output)
        return output

    async def test_departed_server_is_purged_and_present_server_is_kept(self):
        self.join(OTHER)
        await self.store_old(GUILD, OTHER)
        self.assertIn('Removed stored data', await self.ready())
        self.assert_purged(GUILD)
        for data in [self.db.live, *self.db.backups]:
            self.assertEqual(data[OTHER], {'config': OLD, 'stats': (9, 9)})
        self.assertEqual(self.bot.config_cache, {OTHER: OLD})

    async def test_return_while_stored_ids_are_read_keeps_new_data(self):
        await self.store_old(GUILD)
        listing = self.gate('list')
        ready = asyncio.create_task(self.ready())
        await listing.reached()
        await self.return_configured()
        listing.open()
        self.assertNotIn('Removed stored data', await ready)
        self.assert_new_data_kept()

    async def test_return_while_another_server_is_purged_keeps_new_data(self):
        await self.store_old(GUILD, OTHER)
        original = self.db.delete_guild_config

        async def delete(guild_id):
            # La purge du premier serveur laisse au second le temps de revenir.
            await original(guild_id)
            if guild_id == GUILD:
                await self.return_configured(OTHER)

        self.db.delete_guild_config = delete
        self.assertIn('Removed stored data', await self.ready())
        self.assert_purged(GUILD)
        self.assert_new_data_kept(OTHER)

    async def test_purge_queued_behind_reconfiguration_checks_presence_again(self):
        await self.store_old(GUILD)
        writing = self.gate('set', GUILD)
        returned = asyncio.create_task(self.return_configured())
        await writing.reached()
        purge = asyncio.create_task(self.monitor.delete_absent_guild_data(GUILD))
        await asyncio.sleep(0)
        self.assertFalse(purge.done())
        writing.open()
        await returned
        self.assertFalse(await purge)
        self.assert_new_data_kept()

    async def test_refused_purge_does_not_cancel_the_returned_server_scan(self):
        guild = self.join()
        guild.members.append(FakeMember(guild, tag='NEW'))
        await self.configure(guild)
        guild.chunked = False
        scan = asyncio.create_task(self.monitor.scan_guild(guild, 'NEW', [42]))
        await asyncio.wait_for(guild.chunk_started.wait(), 2)
        self.assertFalse(await self.monitor.delete_absent_guild_data(GUILD))
        guild.chunk_release.set()
        self.assertEqual(await scan, {'checked': 1, 'tagged': 1, 'updated': 1})
        self.assertEqual(self.db.live[GUILD]['stats'], (1, 1))

    async def test_reconfiguration_waits_for_started_purge_then_persists(self):
        await self.store_old(GUILD)
        deleting = self.gate('delete', GUILD)
        ready = asyncio.create_task(self.ready())
        await deleting.reached()
        returned = asyncio.create_task(self.return_configured())
        await asyncio.sleep(0)
        self.assertFalse(returned.done())
        deleting.open()
        await asyncio.gather(ready, returned)
        self.assertNotIn(GUILD, self.db.backups[0])
        self.assert_new_data_kept()

    async def test_departure_purges_old_data_before_quick_return_is_configured(self):
        # Le départ observé supprime toujours les anciennes données, même si le
        # bot revient pendant qu'une requête de rôle retarde cette purge.
        guild = self.join()
        member = FakeMember(guild, tag='OLD')
        member.request_started = asyncio.Event()
        member.request_release = asyncio.Event()
        guild.members.append(member)
        await self.store_old(GUILD)
        self.db.live[GUILD]['config']['role_ids'] = [42]
        await self.bot.refresh_cache(GUILD)
        role = asyncio.create_task(self.monitor.on_member_join(member))
        await asyncio.wait_for(member.request_started.wait(), 2)
        removal = asyncio.create_task(self.module.on_guild_remove(self.leave()))
        await asyncio.sleep(0)
        returned = asyncio.create_task(self.return_configured())
        await asyncio.sleep(0)
        member.request_release.set()
        await asyncio.gather(role, removal, returned)
        self.assertNotIn(GUILD, self.db.backups[0])
        self.assert_new_data_kept()

    async def test_purge_without_monitor_also_checks_presence_again(self):
        self.use_monitor(None)
        await self.store_old(GUILD, OTHER)
        await self.bot.cache_lock.acquire()
        ready = asyncio.create_task(self.ready())
        for _ in range(5):
            await asyncio.sleep(0)
        # La purge attend le cache : le serveur revient et réécrit sa base.
        self.join(GUILD)
        await self.db.set_guild_config(GUILD, NEW)
        self.bot.config_cache[GUILD] = dict(NEW)
        self.bot.cache_lock.release()
        await ready
        self.assertEqual(self.db.live[GUILD]['config'], NEW)
        self.assertEqual(self.bot.config_cache, {GUILD: NEW})
        self.assert_purged(OTHER)


if __name__ == '__main__':
    unittest.main()
