# 御剑飞行

[![山巅的白鹤与御剑的女孩](cover.jpg)](sword-flight.mp4)

[观看 26 秒成片](sword-flight.mp4)　·　[查看剪辑表](sword-flight.edl.json)　·　[查看配乐谱](score.json)

第一次离开地面时，她紧张得蹲在剑上。等她再睁开眼，白鹤正从身边飞过。到日出时，她终于敢张开双臂。

## 五个镜头，四次切换

| 时间 | 镜头 | 制作 | 看画面时留意 |
| --- | --- | --- | --- |
| 0–7 秒 | 起剑 | Gemini Omni | 宫殿屋脊移出画面，三个短促的惊呼跟着身体晃动 |
| 7–10 秒 | 穿云 | Seedance mini | 沿用蹲姿和飞行方向，在闭眼时切近景 |
| 10–15 秒 | 静心 | Gemini Omni | 先留出呼吸的空间，11.875 秒笛声进入，随后睁眼 |
| 15–20 秒 | 同行 | Gemini Omni | 切到远景交代山势，鹤鸣相对原始音轨提前约 0.58 秒 |
| 20–26 秒 | 日出 | Gemini Omni | 展臂后留出右侧空间给日出和题字，最后一秒定格 |

成片为 1920 × 1080，24 fps，共 624 帧。剪辑表按零开始计数，列出每段的起始帧与帧数。可用它检查成片切点。原始分镜素材和音效分轨未随附，不能直接用它重新组装整片。

## 离线练习

按[安装说明](../../README.md#环境与安装)准备好 Python 和 FFmpeg，在仓库根目录运行。所有输出写入本地的 `output/`。

```sh
demo=examples/sword-flight
.venv/bin/python scripts/post.py probe "$demo/sword-flight.mp4"
.venv/bin/python scripts/post.py frames "$demo/sword-flight.mp4" \
  --edl "$demo/sword-flight.edl.json" -o output/sword-flight/cuts --sheet
.venv/bin/python "$demo/soundtrack.py"
```

切点总表里每个切点有六张图。先看第 168 帧前后的身体姿态，再看第 240 帧前后的眼睛。两次切换分别换了生成模型，连续的动作能帮助观众跟上视角变化。

[配乐脚本](soundtrack.py)调用项目的合成器，按 96 BPM 合成《乘风过金顶》，再加入筝的滑音和结尾的笛音。可以把 `score.json` 中的 `mix.lead` 调低，重新运行并对比两版 WAV。音效与惊呼只出现在成片混音里。

想从头做一部短片，可从[四秒灯塔练习](../../tests/examples/README.md)开始。以上练习均不需要密钥或付费提交。

## 许可

《御剑飞行》的成片、封面、片中角色美术、剪辑表和配乐（含乐谱与合成脚本）均适用项目的 [MIT 许可证](../../LICENSE)。复制全部或实质性部分时，请随副本保留版权声明和 MIT 许可声明。
