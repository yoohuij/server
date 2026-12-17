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
    return not (state.exists() or pending.exists() or server_lock(i.guild_id).locked())

def protected_report(rows):
    """Read-only report. Never pass raw channel records to migration."""
    names = {int(r['id']): r.get('name') or '이름 없음' for r in rows}
    protected = {}
    for row in rows:
        kind = int(row['type'])
        if kind in (0, 2, 4, 13):
            continue
        protected[int(row['id'])] = f'유형 {kind}'
        if row.get('parent_id'):
            protected.setdefault(int(row['parent_id']), '상위 카테고리')
    if not protected:
        return '보호 유형을 확인하지 못했습니다. 기존 채널을 그대로 유지했습니다.'
    lines = [f'**보호 대상 {len(protected)}개** · 기존 채널을 그대로 유지했습니다.']
    for uid, label in list(protected.items())[:8]:
        name = discord.utils.escape_markdown(names.get(uid, '이름 확인 불가')[:50])
        lines.append(f'• {name} ({label}) · {uid}')
    if len(protected) > 8:
        lines.append(f'외 {len(protected)-8}개')
    return '\n'.join(lines)

async def report_only(i):
    try:
        rows = await i.guild._state.http.get_all_guild_channels(i.guild.id)
        report = protected_report(rows)
    except (discord.DiscordException, AttributeError, KeyError, TypeError, ValueError) as exc:
        print(f'보호 대상 확인 실패 {type(exc).__name__}', flush=True)
        report = '보호 대상 확인 실패 · 채널을 변경하지 않았습니다.'
    return await i.followup.send(report, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

def needs_protection(channels):
    return any(c.type.value not in (0, 2, 4, 13) for c in channels)

def snapshot(channels):
    return {(c.id, c.name, c.type, c.category_id) for c in channels}

def announcement(text):
    body = text.strip().replace('@everyone', '@\u200beveryone').replace('@here', '@\u200bhere')
    if not body:
        raise ValueError('공지 내용을 입력하세요.')
    message = '@everyone\n' + body
    if len(message.encode('utf-16-le')) > 4000:
        raise ValueError('이모지를 포함한 공지가 너무 깁니다. 내용을 줄여 주세요.')
    return message

async def migrate(g, expected, caller, message):
    STATE, PENDING, DRAFT = paths(g.id)
    try:
        old = await g.fetch_channels()
    except discord.InvalidData:
        return '미지원 채널 감지 · 삭제 전에 중단했습니다.'
    if needs_protection(old):
        return '보호 대상 감지 · 삭제 전에 중단했습니다.'
    fresh = await bot.fetch_guild(g.id)
    if fresh.id != g.id or caller not in (fresh.owner_id, bot.creator_id) or snapshot(old) != expected:
        return '소유자 또는 채널 구성이 변경되어 중단했습니다.'
    if 'COMMUNITY' in fresh.features:
        return '커뮤니티 필수 채널이 있어 중단했습니다. 커뮤니티 설정을 확인하세요.'
    if STATE.exists():
        return '이미 이전을 시작한 서버입니다. 중복 삭제를 차단했습니다.'
    if not g.me.guild_permissions.administrator and not all(
        c.permissions_for(g.me).manage_channels and c.permissions_for(g.me).view_channel for c in old
    ):
        return '기존 채널 전체에 대한 보기 및 관리 권한이 필요합니다.'
    reason = f'서버이전 승인자 {caller}'
    p = g.me.guild_permissions
    if not p.mention_everyone:
        return '봇에 @everyone 멘션 권한이 없어 삭제 전에 중단했습니다.'
    if not p.administrator and not all((p.manage_channels, p.manage_roles, p.view_channel,
            p.send_messages, p.embed_links, p.create_public_threads,
            p.create_private_threads, p.send_messages_in_threads)):
        return '새 채널 생성 및 권한 설정에 필요한 서버 권한이 부족합니다.'
    if PENDING.exists():
        return '이전 작업이 이미 진행 중입니다.'
    with PENDING.open('x') as f:
        f.write('deleting')
    DRAFT.write_text(message, encoding='utf-8')
    for channel in sorted(old, key=lambda c: c.type == discord.ChannelType.category):
        try:
            await channel.delete(reason=reason)
        except discord.NotFound:
            continue
        except discord.HTTPException as exc:
            return f'삭제 중단 · 채널 {channel.id} · 오류 {exc.code}. 이미 삭제한 채널은 복구되지 않습니다.'
    if await g.fetch_channels():
        return '남은 채널이 있어 생성을 중단했습니다. 서버 구성을 확인하세요.'
    PENDING.write_text('creating')
    return await finish_creation(g, reason)

async def finish_creation(g, reason):
    STATE, PENDING, DRAFT = paths(g.id)
    if not PENDING.exists() or PENDING.read_text() != 'creating':
        return '생성 대기 상태가 아닙니다.'
    channels = await g.fetch_channels()
    if (any(c.type != discord.ChannelType.text or c.name not in (LEAVE, '서버이전') for c in channels)
            or len({c.name for c in channels}) != len(channels)):
        return '예상하지 못한 채널이 있어 생성 중단'
    existing = {c.name: c for c in channels}
    private = {g.default_role: discord.PermissionOverwrite(view_channel=False),
               g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)}
    public = {g.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False,
              create_public_threads=False, create_private_threads=False, send_messages_in_threads=False),
              g.me: private[g.me]}
    log = existing.get(LEAVE) or await g.create_text_channel(LEAVE, overwrites=private, reason=reason)
    if STATE.exists() and STATE.read_text() != str(log.id):
        return '퇴장로그 ID 불일치로 중단했습니다.'
    if log.permissions_for(g.default_role).view_channel:
        return '퇴장로그를 비공개로 설정하세요.'
    STATE.write_text(str(log.id))
    notice = existing.get('서버이전') or await g.create_text_channel('서버이전', overwrites=public, reason=reason)
    keep = {log.id, notice.id}
    remaining = await g.fetch_channels()
    if {c.id for c in remaining} != keep:
        return '최종 채널 구성이 예상과 다릅니다. 남은 채널을 확인하세요.'
    await log.edit(position=0, reason=reason)
    if not DRAFT.exists():
        PENDING.unlink()
        return '채널 생성 완료 · 저장된 공지가 없습니다.'
    perms = notice.permissions_for(g.me)
    if not (perms.send_messages and perms.mention_everyone):
        return '공지 전송 권한을 복구하고 봇을 재시작하세요.'
    message = DRAFT.read_text(encoding='utf-8')
    # 전송 결과를 알 수 없는 경우 재시작으로 중복 멘션하지 않는다.
    PENDING.write_text('sending')
    await notice.send(message, allowed_mentions=discord.AllowedMentions(
        everyone=True, users=False, roles=False, replied_user=False))
    DRAFT.unlink()
    PENDING.unlink()
    return '이전 완료 · 서버이전 채널에 전체 공지를 전송했습니다.'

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
            _, pending, _ = paths(guild.id)
            async with server_lock(guild.id):
                if pending.exists() and pending.read_text() == 'creating':
                    print(await finish_creation(guild, '승인된 이전의 채널 생성 재개'), flush=True)
        except (discord.DiscordException, OSError, ValueError) as exc:
            print(f'{guild.id} 초기화 오류 {exc}', flush=True)

class Confirm(discord.ui.View):
    def __init__(self, channels, message, i):
        self.source = (i.guild_id, i.user.id)
        self.message = message
        super().__init__(timeout=60)
        self.expected = snapshot(channels)

    @discord.ui.button(label='영구 삭제 후 전체 공지', style=discord.ButtonStyle.danger)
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
                result = f'작업 중단 · {exc}. 일부 변경이 남아 있을 수 있습니다.'
            print(result, flush=True)
            with suppress(discord.HTTPException):
                await i.user.send(result)
            with suppress(discord.HTTPException):
                await i.edit_original_response(content=result, view=None)

    @discord.ui.button(label='취소')
    async def cancel(self, i: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await i.response.edit_message(content='취소했습니다.', view=None)

@tree.command(name='서버이전', description='채널 전체 삭제 전 대상 확인')
@app_commands.guild_only()
async def preview(i: discord.Interaction):
    if not available(i):
        return await i.response.send_message('봇 소유자 또는 이 서버 소유자만 서버별 최초 1회 실행할 수 있습니다.', ephemeral=True)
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
        channels = await i.guild.fetch_channels()
        if needs_protection(channels):
            return await report_only(i)
    except discord.InvalidData:
        return await report_only(i)
    except (discord.DiscordException, ValueError):
        return await i.followup.send('전체 채널 조회 실패로 중단했습니다.', ephemeral=True)
    categories = sum(c.type == discord.ChannelType.category for c in channels)
    await i.followup.send(f'**{discord.utils.escape_markdown(i.guild.name)}** ({i.guild_id})\n'
        f'기존 카테고리 {categories}개와 채널 {len(channels)-categories}개, 그 안의 스레드와 대화가 영구 삭제됩니다.\n'
        '삭제 후 퇴장로그와 서버이전을 각각 1개 생성합니다. 복구할 수 없습니다. 60초 이내에 결정하세요.',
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
