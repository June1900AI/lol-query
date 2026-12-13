# LOL 战绩查询（免费版）

![界面预览](docs/screenshot.png)

![实时对局](docs/live.png)

本机客户端直查，**隐藏战绩同样可见**，不吃任何网站额度，不登录任何第三方站点。

原理：Riot 客户端（LCU）在你电脑上开了一个本地 HTTPS 接口，游戏本身查询战绩走的就是它。
隐藏战绩只对「网页/APP 接口」隐藏，对本地 LCU 不设防。本程序读 `LeagueClientUx.exe` 的
`--app-port` 与 `--remoting-auth-token`（`lockfile` 同源），直连本机 `127.0.0.1:port` 取数据。

## 用法

1. 先开 LOL 客户端并**登录**（国服 WeGame 启动即可）。
2. 双击 `LOL战绩查询.exe`（或 `python lolquery.py`）。
3. 输入 `名字#编号` 回车。编号是英雄联盟 ID 后面的那串数字，界面右上角会显示当前连接的客户端。

命令行：

```bash
python lolquery.py "名字#编号"                 # 命令行直接出表格
python lolquery.py "名字#编号" --json          # 输出 JSON 到终端
python lolquery.py "名字#编号" --limit 40      # 查更多场（默认 20，上限 200）
python lolquery.py --prefill "名字#编号"       # 开 GUI 并自动查询
python lolquery.py --port 8834 --token xxxx   # 手动指定 LCU 凭据
python lolquery.py --demo                     # 演示模式：虚构数据，不需要客户端
```

> 上图就是用 `--demo` 生成的，人物与对局全为虚构。

## 功能

- 最近战绩：模式、英雄、KDA、补刀、伤害、时长、胜负，英雄头像与装备图标实时拉取并缓存。
- 右侧单局详情：双方 10 人、等级、英雄、7 件装备、KDA/补刀/伤害、团队击杀与经济。
- **开黑识别**：默认把最近 20 局里「同队 ≥2 次」的人聚成车队，并在每局的对手/队友列表里
  用颜色描边 + 组号角标标出；左卡片上显示「本局 N 人同队」。
- **启动即查本人**：连上客户端后自动查询当前登录账号，不用手输。
- **最近查询**：查过的人以头像卡片排在顶部（带大区/等级），点一下即可切换；`清空` 可删除。
  记录保存在 `%APPDATA%\LOLQuery\history.json`，最多 12 条。
- **鼠标交互**：移到左侧任一局 → 整行变绿/红、英雄名放大；单击即展开右侧 10 人。
  移到右侧任一玩家 → 整行变蓝、ID 放大变白、右端浮出「查看 ›」；单击直接查**他的**战绩。
- **MVP / SVP**：按 KDA、击杀参与、伤害、补刀、经济、视野合成分数，胜方最高为 MVP（金色角标），
  负方最高为 SVP（灰蓝角标）；本人拿到的会直接标在战绩卡片上。
- **实时对局**：右上角「实时对局」打开本局双方 10 人的**英雄 + 昵称**，只读取一次（不轮询、不刷新，
  也不打对局内数据接口的每帧数据），需要时点「重新读取」再看一眼。**点任意昵称**就能在主界面查他的历史战绩。
  对局结束后的完整战绩，回到主界面按昵称查即可。

## 原理/接口

| 用途 | 接口 |
| --- | --- |
| 定位客户端 | `lockfile` / `LeagueClientUx.exe` 命令行里的 `--app-port`、`--remoting-auth-token` |
| 按名查询 | `GET /lol-summoner/v1/summoners?name=`、`?id=`，或 `/lol-summoner/v2/summoners/puuid/{puuid}` |
| 战绩列表 | `GET /lol-match-history/v1/products/lol/{puuid}/matches?begIndex=&endIndex=` |
| 单局详情 | `GET /lol-match-history/v1/games/{gameId}` |
| 段位 | `GET /lol-ranked/v1/current-ranked-stats` |
| 头像/英雄/装备 | `/lol-game-data/assets/...`、`/lol-game-data/assets/v1/champion-icons/{id}.png` |
| 当前阶段 | `GET /lol-gameflow/v1/gameflow-phase`（Lobby / ChampSelect / InProgress …） |
| 选人阵容 | `GET /lol-champ-select/v1/session` |
| 对局中数据 | `GET https://127.0.0.1:2999/liveclientdata/allgamedata`（无需凭据、自签证书） |

认证：`Authorization: Basic base64("riot:" + token)`，自签证书需要跳过校验。
`2999` 的实时对局接口只在**游戏进程运行期间**存在，且没有鉴权；它给的是本局内存里的数据，
所以「实时」只能看当前这一局，不能查别人的对局。
端口和 token 每次启动都会变，程序会自动重读；断线后点「连接客户端」重连。

## 打包成单文件 exe

```bash
pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name "LOL战绩查询" \
  --add-data "lolquery.ico;." --add-data "lolquery.png;." \
  --icon lolquery.ico --clean lolquery.py
```

产物在 `dist/LOL战绩查询.exe`，约 18 MB，免安装。源码本身只依赖 Python 标准库
（urllib / ssl / tkinter / json），装好 Python 3.9+ 就能直接跑。

## 目录

```
lolquery.py      主程序（约 2000 行，单文件，无第三方依赖）
lolquery.ico/.png 图标
docs/            界面截图
README.md
```

## 注意

- 只读本地接口，不修改账号数据、不代打、不绕过封禁；仅在本机运行。
- 战绩「隐藏」只是不给第三方网页看，你仍然会看到**自己客户端有权看到**的内容。
- 数据来自 Riot 官方客户端，无需任何 key，也不会消耗任何网站额度。
