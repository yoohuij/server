import json
import time
import asyncio
import os
from pathlib import Path
from contextlib import suppress
import discord
from discord import app_commands
from dotenv import load_dotenv
from member_logs import LEAVE, make_embed

load_dotenv()
def paths(guild_id):
    return (Path(f'leave-{guild_id}.txt'), Path(f'leave-{guild_id}-pending.txt'),
            Path(f'leave-{guild_id}-notice.txt'))

locks = {}
def server_lock(guild_id):
    return locks.setdefault(guild_id, asyncio.Lock())

intents = discord.Intents.default()
intents.members = True

class Migration(discord.Client):
    async def setup_hook(self):
        app = await self.application_info()
        self.creator_id = app.team.owner_id if app.team else app.owner.id

bot = Migration(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(bot)

def owner(i):
    return (i.guild is not None and i.guild_id == i.guild.id
            and i.user.id in (i.guild.owner_id, bot.creator_id))

def available(i):
    if not owner(i):
        return False
    state, pending, _ = paths(i.guild_id)
    return not (state.exists() or pending.exists() or backup_path(i.guild_id).exists() or server_lock(i.guild_id).locked())

def announcement(text):
    body = text.strip().replace('@everyone', '@\u200beveryone').replace('@here', '@\u200bhere')
    if not body:
        raise ValueError('공지 내용을 입력하세요.')
    message = '@everyone\n' + body
    if len(message.encode('utf-16-le')) > 4000:
        raise ValueError('이모지를 포함한 공지가 너무 깁니다. 내용을 줄여 주세요.')
    return message

def backup_path(gid):
    return Path(f'leave-{gid}-archive.txt')

def save(gid, data):
    path = backup_path(gid)
    temp = path.with_name(f'leave-{gid}-writing.txt')
    with temp.open('w', encoding='utf8') as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)

async def inventory(g):
    # fetch_channels() fails the entire list on unknown Discord types.
    rows = await g._state.http.get_all_guild_channels(g.id)
    return {int(r['id']): r for r in rows}

def plan(rows):
    protected = set()
    targets = []
    for uid, row in rows.items():
        kind = int(row['type'])
        if kind in (0, 2, 13):
            targets.append(uid)
        elif kind != 4:
            protected.add(uid)
            if row.get('parent_id'):
                protected.add(int(row['parent_id']))
    return sorted(set(targets) - protected), protected

def settings(row):
    return dict(parent_id=row.get('parent_id'), position=row['position'],
                permission_overwrites=row['permission_overwrites'])

def snapshot(rows):
    return {uid: (row['type'], row.get('name'), row.get('parent_id'),
                  row.get('position'), row.get('permission_overwrites'))
            for uid, row in rows.items()}

def private_acl(g):
    return {g.default_role: discord.PermissionOverwrite(view_channel=False),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)}

def hidden_acl(g):
    view = discord.Permissions(view_channel=True).value
    return [{'id': str(g.id), 'type': 0, 'allow': '0', 'deny': str(view)},
            {'id': str(g.me.id), 'type': 1, 'allow': str(view), 'deny': '0'}]

async def restore(g, reason):
    path = backup_path(g.id)
    data = json.loads(path.read_text(encoding='utf8'))
    if data['guild'] != g.id:
        raise ValueError('복구 파일의 서버 ID가 다릅니다.')
    rows = await inventory(g)
    targets, protected = plan(rows)
    failed = []
    http = g._state.http
    # Only edit IDs recorded before attempted writes, never newly discovered channels.
    for item in sorted(data['items'], key=lambda t: t['before']['position']):
        uid = item['id']
        if item.get('restored'):
            continue
        if (uid not in targets or rows[uid]['type'] != item['type']
                or str(rows[uid].get('parent_id')) not in
                (str(item['archive']), str(item['before']['parent_id']))):
            failed.append(uid)
            continue
        try:
            await http.edit_channel(uid, reason=reason, **item['before'])
        except discord.HTTPException:
            failed.append(uid)
            continue
        item['restored'] = True
        save(g.id, data)
    if data.get('notice') in rows:
        uid = data['notice']
        if uid not in targets or rows[uid]['type'] != 0:
            failed.append(uid)
        else:
            await http.edit_channel(uid, reason=reason, permission_overwrites=hidden_acl(g))
    if failed:
        return f'일부 복구 실패 {len(failed)}개 · {failed[:6]} · 권한과 분류 확인 후 /이전복구 재시도'
    paths(g.id)[0].unlink(missing_ok=True)
    path.replace(path.with_name(f'leave-{g.id}-restored-{time.time_ns()}.txt'))
    return '기존 채널 복구 완료 · 퇴장 기록을 중지했습니다. 새 채널과 보관함은 비공개로 남습니다.'

async def migrate(g, expected, caller, message):
    fresh = await bot.fetch_guild(g.id)
    rows = await inventory(g)
    if caller not in (fresh.owner_id, bot.creator_id) or snapshot(rows) != expected:
        return '소유자 또는 채널 구성이 변경됐습니다. 다시 확인하세요.'
    if 'COMMUNITY' in fresh.features:
        return '커뮤니티 서버에서는 필수 채널 보호를 위해 실행하지 않습니다.'
    if any(p.exists() for p in (*paths(g.id), backup_path(g.id))):
        return '이전 기록이 남아 있습니다. 상태 파일을 확인하세요.'
    targets, _ = plan(rows)
    groups = (len(targets) + 49) // 50
    if len(rows) + groups + 2 > 500:
        return '보관 카테고리 및 새 채널을 만들 공간이 부족합니다.'
    p = g.me.guild_permissions
    if not p.administrator and not all((p.manage_channels, p.manage_roles, p.view_channel,
            p.send_messages, p.read_message_history, p.embed_links, p.mention_everyone, p.create_public_threads,
            p.create_private_threads, p.send_messages_in_threads)):
        return '봇의 채널 관리, 역할 관리, 공지 및 스레드 권한을 확인하세요.'
    for uid in targets:
        channel = g.get_channel(uid)
        perms = channel.permissions_for(g.me) if channel else None
        if not perms or not (perms.view_channel and perms.manage_channels and perms.manage_roles):
            return f'채널 {uid}의 보기 및 관리 권한을 확인하세요.'
    reason = f'서버이전 승인자 {caller}'
    data = {'guild': g.id, 'items': []}
    save(g.id, data)
    private = private_acl(g)
    public = {g.default_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False,
              create_public_threads=False, create_private_threads=False, send_messages_in_threads=False),
              g.me: private[g.me]}
    try:
        log = await g.create_text_channel(LEAVE, overwrites=private, reason=reason)
        data['log'] = log.id
        save(g.id, data)
        notice = await g.create_text_channel('서버이전', overwrites=public, reason=reason)
        data['notice'] = notice.id
        save(g.id, data)
        for start in range(0, len(targets), 50):
            category = await g.create_category(f'이전 보관함 {start//50+1}', overwrites=private, reason=reason)
            for uid in targets[start:start+50]:
                row = rows[uid]
                data['items'].append(dict(id=uid, type=row['type'], before=settings(row), archive=category.id))
                save(g.id, data)
                await g._state.http.edit_channel(uid, reason=reason, parent_id=category.id,
                                                  permission_overwrites=hidden_acl(g))
        paths(g.id)[0].write_text(str(log.id))
    except Exception:
        print(await restore(g, '이전 중단으로 자동 복구'), flush=True)
        raise
    try:
        await notice.send(message, allowed_mentions=discord.AllowedMentions(
            everyone=True, users=False, roles=False, replied_user=False))
    except discord.HTTPException:
        return '보관 완료 · 공지 전송 결과를 확인하세요. 중복 방지를 위해 재전송하지 않습니다.'
    return f'채널 {len(targets)}개 보관 완료 · 공지 1회 전송 · /이전복구로 되돌릴 수 있습니다.'

@tree.command(name='이전복구', description='보관한 채널의 분류와 권한 복구')
@app_commands.guild_only()
async def recover(i: discord.Interaction):
    if not owner(i) or server_lock(i.guild_id).locked() or not backup_path(i.guild_id).exists():
        return await i.response.send_message('실행 권한과 복구 가능 상태를 확인하세요.', ephemeral=True)
    async with server_lock(i.guild_id):
        await i.response.defer(ephemeral=True)
        try:
            if i.user.id not in ((await bot.fetch_guild(i.guild_id)).owner_id, bot.creator_id):
                return await i.followup.send('서버 소유자 또는 봇 소유자만 복구할 수 있습니다.', ephemeral=True)
            result = await restore(i.guild, f'이전 복구 {i.user.id}')
        except Exception as exc:
            result = f'복구 중단 · {exc} · 상태 파일을 보존하고 /이전복구를 다시 실행하세요.'
        await i.followup.send(result, ephemeral=True)

@bot.event
async def on_guild_join(guild):
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)

@bot.event
async def on_ready():
    for guild in bot.guilds:
        if guild.unavailable:
            continue
        try:
            await on_guild_join(guild)
        except (discord.DiscordException, OSError, ValueError) as exc:
            print(f'{guild.id} 초기화 오류 {exc}', flush=True)

class Confirm(discord.ui.View):
    def __init__(self, channels, message, i):
        self.source = (i.guild_id, i.user.id)
        self.message = message
        super().__init__(timeout=60)
        self.expected = snapshot(channels)

    @discord.ui.button(label='보관 후 전체 공지', style=discord.ButtonStyle.danger)
    async def approve(self, i: discord.Interaction, button: discord.ui.Button):
        lock = server_lock(i.guild_id)
        if not available(i) or (i.guild_id, i.user.id) != self.source or self.is_finished():
            return await i.response.send_message('실행할 수 없습니다.', ephemeral=True)
        self.stop()
        async with lock:
            await i.response.edit_message(content='이전 작업을 시작합니다.', view=None)
            try:
                result = await migrate(i.guild, self.expected, i.user.id, self.message)
            except (discord.DiscordException, OSError, ValueError) as exc:
                result = f'작업 중단 · {exc}. 변경이 남아 있으면 /이전복구를 실행하세요.'
            print(result, flush=True)
            with suppress(discord.HTTPException):
                await i.user.send(result)
            with suppress(discord.HTTPException):
                await i.edit_original_response(content=result, view=None)

    @discord.ui.button(label='취소')
    async def cancel(self, i: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await i.response.edit_message(content='취소했습니다.', view=None)

@tree.command(name='서버이전', description='채널 보관 및 이전 공지 미리보기')
@app_commands.guild_only()
async def preview(i: discord.Interaction):
    if not available(i):
        return await i.response.send_message('서버 소유자 또는 봇 소유자만 실행할 수 있습니다. 이전 상태를 확인하세요.', ephemeral=True)
    await i.response.send_modal(NoticeModal())

class NoticeModal(discord.ui.Modal, title='서버이전 공지 작성'):
    body = discord.ui.TextInput(label='서버이전 채널에 보낼 내용', style=discord.TextStyle.paragraph,
                                placeholder='새 서버 링크와 안내를 입력하세요. @everyone은 자동으로 붙습니다.',
                                required=True, max_length=1990)

    async def on_submit(self, interaction: discord.Interaction):
        await show_preview(interaction, self.body.value)

async def show_preview(i, text):
    if not available(i):
        return await i.response.send_message('이전 상태 또는 권한을 확인하세요.', ephemeral=True)
    try:
        message = announcement(text)
    except ValueError as e:
        return await i.response.send_message(str(e), ephemeral=True)
    await i.response.defer(ephemeral=True)
    try:
        channels = await inventory(i.guild)
        targets, protected = plan(channels)
    except (discord.DiscordException, AttributeError, ValueError, KeyError, TypeError):
        return await i.followup.send('전체 채널 조회 실패로 중단했습니다.', ephemeral=True)
    names = ', '.join(discord.utils.escape_markdown(str(channels.get(uid, {}).get('name') or uid)[:40])
                      for uid in sorted(protected)[:8])
    await i.followup.send(f'**{discord.utils.escape_markdown(i.guild.name)}** ({i.guild_id})\n'
        f'일반 채널 {len(targets)}개를 비공개 보관함으로 옮깁니다. 기존 카테고리는 유지합니다.\n'
        f'미지원 채널 및 상위 분류 {len(protected)}개 유지 · 기존 공개 여부도 유지됩니다. {names}\n'
        '비공개 퇴장로그와 공개 서버이전을 만들고 전체 공지를 한 번 보냅니다.\n'
        '60초 안에 승인하세요. /이전복구로 권한과 분류를 복구해도 발송한 알림은 취소되지 않습니다.',
        embed=discord.Embed(title='서버이전 · 전체 멘션 공지 미리보기', description=message),
        allowed_mentions=discord.AllowedMentions.none(), view=Confirm(channels, message, i), ephemeral=True)

@bot.event
async def on_member_remove(member):
    STATE, _, _ = paths(member.guild.id)
    if not STATE.exists():
        return
    channel = member.guild.get_channel(int(STATE.read_text()))
    if not isinstance(channel, discord.TextChannel):
        return
    now = discord.utils.utcnow()
    count = member.guild.member_count
    banner = None
    with suppress(discord.HTTPException):
        banner = (await bot.fetch_user(member.id)).banner
    await channel.send(embed=make_embed(member, False, now, banner=banner, member_count=count),
                       allowed_mentions=discord.AllowedMentions.none())

if __name__ == '__main__':
    bot.run(os.environ['DISCORD_TOKEN'])
