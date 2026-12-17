import discord

LEAVE = '퇴장로그'

def make_embed(member, joined, now, inviter=None, banner=None, member_count=None):
    event_time = (member.joined_at or now) if joined else now
    label = '입장시각' if joined else '퇴장시각'
    name = discord.utils.escape_markdown(member.display_name)
    description = f'{member.mention}\n{name} ({member.id})\n\n{label} : {discord.utils.format_dt(event_time, "F")}\n\n계정생성시각 : {discord.utils.format_dt(member.created_at, "F")} ({discord.utils.format_dt(member.created_at, "R")})'
    if joined:
        description += f'\n\n초대유저 : {inviter or "#n/0"}'
    count_text = f'{member_count:,}명' if member_count is not None else '확인 불가'
    description += f'\n\n{discord.utils.format_dt(event_time, "R")} · 서버 인원 {count_text}'
    embed = discord.Embed(description=description, colour=discord.Colour.blue() if joined else discord.Colour.red())
    embed.set_thumbnail(url=str(member.display_avatar.url))
    if banner:
        embed.set_image(url=str(banner.url))
    return embed

