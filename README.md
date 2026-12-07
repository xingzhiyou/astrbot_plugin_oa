# 群任务 OA

在 QQ 群内用卡片布置、查询和跟进任务。支持 AstrBot 的 QQ 官方机器人 WebSocket 和 Webhook 适配器。

## 安装

在 AstrBot 4.30.0-beta.2 或兼容版本上，将本目录复制为运行实例的 `data/plugins/astrbot_plugin_oa`，然后重载插件或重启 AstrBot。如果设置了 `ASTRBOT_ROOT`，请使用该目录下的 `data/plugins`。

在测试群中确认机器人可以发送带回调按钮的 Markdown 卡片，并在群设置中启用「机器人主动在群聊内发言」。如果指派或查询时 QQ 没有提供成员 @ 信息，将「机器人可获取的群聊消息范围」设为「获取群内全部消息」。Webhook 接入需在 QQ 开放平台订阅按钮交互事件和所用的群消息事件。[QQ 官方机器人 WebSocket 配置](https://github.com/AstrBotDevs/AstrBot/blob/master/docs/zh/platform/qqofficial/websockets.md) · [Webhook 配置](https://github.com/AstrBotDevs/AstrBot/blob/master/docs/zh/platform/qqofficial/webhook.md)

## 在群里使用

1. 发送 `@机器人 /oa` 打开面板。
2. 点「布置任务」，发送 `@机器人 @小王 明天18:00 提交周报`，再点「确认提交」。用 QQ 的 @ 菜单选择一位群成员。也可用 `YYYY-MM-DD HH:MM` 或 `12月9号`，只填月日时按本年当天 23:59 截止。
3. 点「按负责人查询」，直接发送 `@机器人 @小王`。同群任意成员都能查看小王当前的任务和历史任务。机器人能收到全量群消息时，填写卡片表单可以省略 `@机器人`。
4. 布置人和当前负责人可从任务卡修改内容、截止时间和负责人，也可完成或删除任务。删除需要确认，之后任务显示为「已取消」。操作记录从任务卡打开。

提醒在北京时间截止日前一天和当天 09:00 发送。当天早于 09:00 截止时，第二次提醒改在截止时刻发送。改期会重排提醒，完成或取消会停止后续提醒。机器人短时离线后，可补发仍处于原提醒日期内且任务仍待完成的提醒。已知请求尚未发出时会重试，投递结果不明时保留记录供排查。

任务、历史和提醒投递记录保存在 `data/plugin_data/astrbot_plugin_oa/oa.sqlite3`。定时群发及卡片的实际可用性取决于你的 QQ 机器人和群设置。建议在测试群分别验证成员原生 @、按钮回调、重启后无需新群消息的提醒，以及 QQ 客户端是否对提醒中的 @ 产生通知。

## 本地测试

克隆本仓库为 `astrbot_plugin_oa`，使用安装好开发依赖的 AstrBot 环境。从插件仓库根目录运行以下命令。

```sh
PYTHONPATH="/path/to/AstrBot:.." /path/to/AstrBot/.venv/bin/python -m pytest -q tests
```
