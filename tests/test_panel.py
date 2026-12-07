"""Thread-panel contract on real stdio. Fake host metadata, real ledger/worker transitions."""
import asyncio
import tempfile
import unittest
from test_stdio import client
from relay.panel import URI, MIME


class PanelWire(unittest.IsolatedAsyncioTestCase):
    async def test_two_chats_same_workspace(self):
        with tempfile.TemporaryDirectory() as wd:
            async with client(wd) as (session, _):
                async def invoke(chat, name, **args):
                    out = await session.call_tool(name, args, meta={'openai/session': chat} if chat else None)
                    self.assertFalse(out.isError, out.content)
                    return out.structuredContent
                tool = next(t for t in (await session.list_tools()).tools if t.name == 'open_progress_panel')
                self.assertEqual(tool.meta['ui']['resourceUri'], URI)
                self.assertEqual(tool.meta['openai/ui']['entrypoints'], [{'type': 'thread'}])
                self.assertNotIn('ctx', tool.inputSchema['properties'])
                resource, = (await session.read_resource(URI)).contents
                self.assertEqual(resource.mimeType, MIME)
                self.assertIn('panel_snapshot', resource.text)
                rooms = [(await invoke(c, 'open_room', workspace=wd, goal=c))['id'] for c in ['A', 'B']]
                for chat, room in zip('AB', rooms):
                    self.assertEqual((await invoke(chat, 'open_progress_panel'))['room_id'], room)
                job = await invoke('A', 'dispatch', room_id=rooms[0], agent='antigravity', task='private-to-A')
                await invoke('B', 'dispatch', room_id=rooms[1], agent='claude', task='private-to-B')
                states = set()
                for _ in range(60):
                    data = await invoke('A', 'panel_snapshot', room_id=rooms[0]); row, = data['runs']
                    self.assertEqual(row['id'], job['id']); states.add(row['state'])
                    if row['state'] == 'done': break
                    await asyncio.sleep(.1)
                self.assertTrue({'done', 'running'} <= states, states)
                self.assertNotIn('private-to-A', str(await invoke('B', 'panel_snapshot')))
                self.assertFalse((await invoke('B', 'panel_snapshot', room_id=rooms[0]))['bound'])
                self.assertFalse((await invoke(None, 'open_progress_panel'))['bound'])
                self.assertEqual((await invoke(None, 'open_progress_panel', room_id=rooms[0]))['room_id'], rooms[0])
            async with client(wd) as (session, _):
                self.assertEqual((await invoke('B', 'panel_snapshot'))['room_id'], rooms[1])
