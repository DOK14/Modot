"""Conversation tools for generating and retaining Grok Imagine media."""

from . import agent_gateway, artifacts, grok_imagine as imagine, image_evidence, permissions, workbench as W
from .conversation_access import live_guard
from .tools import Tool, current_call


def install(registry, session, provider):
    chain = getattr(provider, 'chain', None)
    selected = chain[0] if chain else provider
    try:
        connection = imagine.connection(selected=selected)
    except imagine.ImagineError:
        return

    def generate_image(prompt, title, aspect_ratio=None):
        check = live_guard(session)
        if not isinstance(title, str) or not title.strip():
            raise W.Problem('invalid_title', '请提供非空的图片标题。')
        try:
            payload = imagine.image_payload(prompt, aspect_ratio=aspect_ratio)
        except imagine.ImagineError as failure:
            raise W.Problem(failure.code, str(failure), 400) from None
        permissions.authorize(dict(kind='generate-image', provider='Grok Imagine', title=title,
                                   url=connection.base_url + '/images/generations', **payload), validate_live=check)
        check()
        try:
            current = imagine.connection(connection.identity, selected=selected)
            data, mime = imagine.generate_image(current, prompt, aspect_ratio=aspect_ratio)
        except imagine.ImagineError as failure:
            raise W.Problem(failure.code, str(failure), failure.status or 502) from None
        from PIL import Image

        try:
            width, height = image_evidence.decode(data, 'PNG' if mime == 'image/png' else 'JPEG')
        except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise W.Problem('invalid_image_output', 'Grok 返回的图片无法解码。', 502) from None
        source = dict(current_call(), actor='agent', model=imagine.IMAGE_MODEL)
        entry = artifacts.publish(session.dir.name, {'title': title}, source,
                                  prepared_image=(data, mime, {'width': width, 'height': height}),
                                  validate_input=check)
        version = entry['version']
        ref = f"retained-output:{entry['id']}/{version['id']}"
        return dict(ok=True, artifactId=entry['id'], versionId=version['id'], mime=mime,
                    bytes=version['bytes'], width=width, height=height, markdown=f'![生成图片]({ref})')

    def generate_video(**args):
        return agent_gateway.call('imagine-video-start', connection_id=connection.identity, **args)

    string = dict(type='string')
    registry.add(Tool('generate_image', '仅在用户要求生成图片时使用已配置的 Grok Imagine。'
                      '保存原图到当前会话成果，将回执的 markdown 原样放入答复以显示图片。',
                      dict(type='object', required=['prompt', 'title'], additionalProperties=False,
                           properties=dict(prompt=string, title=string,
                                           aspect_ratio=dict(type='string', enum=list(imagine.IMAGE_ASPECT_RATIOS)))),
                      generate_image, zone='offflow', kind='output'))
    registry.add(Tool('generate_video', '仅在用户要求生成视频时提交 Grok Imagine 后台任务。'
                      '收到已接收回执后继续处理本轮或答复用户。完成后会自动在原会话显示可预览和下载的成果。'
                      '仅当用户主动询问进度时，需要查询已有任务。',
                      dict(type='object', required=['prompt', 'title'], additionalProperties=False,
                           properties=dict(prompt=string, title=string, duration=dict(type='integer', minimum=1, maximum=15),
                                           aspect_ratio=dict(type='string', enum=list(imagine.VIDEO_ASPECT_RATIOS)),
                                           resolution=dict(type='string', enum=list(imagine.VIDEO_RESOLUTIONS)),
                                           generate_audio=dict(type='boolean'))),
                      generate_video, zone='offflow', kind='output'))
    registry.add(Tool('read_video_generation', '查看当前会话的视频生成任务状态与已保存成果。'
                      '省略 operation_id 时列出本会话全部视频任务（排队中/已完成/失败/待核对）及对应成果编号；传入 operation_id 时查看单条详情。',
                      dict(type='object', required=[], additionalProperties=False,
                           properties=dict(operation_id=string)),
                      agent_gateway.adapter('imagine-video-status'), zone='offflow', kind='read', readonly=True))
    registry.add(Tool('cancel_video_generation', '取消本会话排队中或轮询中的视频生成任务（停止后续轮询与发布；不会删除已完成的视频成果）。',
                      dict(type='object', required=['operation_id'], additionalProperties=False,
                           properties=dict(operation_id=string)),
                      agent_gateway.adapter('imagine-video-cancel'), zone='offflow', kind='lifecycle'))
