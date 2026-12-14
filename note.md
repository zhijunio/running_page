1、下载

```bash
git clone git@github.com:yihong0618/running_page.git
cd running_page
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e . -r requirements-dev.txt
pnpm install
pnpm develop
```

Python 版本使用 `.python-version` 记录，依赖由 `pyproject.toml` 和 requirements 文件声明。项目使用标准库 `venv` 隔离依赖，运行 Python 脚本时使用 `.venv/bin/python`。

2. 下载跑步数据：

```bash
.venv/bin/python run_page/keep_sync.py $KEEP_MOBILE $KEEP_PASSWORD --with-gpx --sync-types=running
.venv/bin/python run_page/coros_sync.py $COROS_ACCOUNT $COROS_PASSWORD

echo "https://www.strava.com/oauth/authorize?client_id=${STRAVA_CLIENT_ID}&response_type=code&redirect_uri=http://localhost/exchange_token&approval_prompt=force&scope=read_all,profile:read_all,activity:read_all,profile:write,activity:write"

curl -X POST https://www.strava.com/oauth/token \
-F client_id=${STRAVA_CLIENT_ID} \
-F client_secret=${STRAVA_CLIENT_SECRET} \
-F code=686a5be979be1c749e92b0326a1dcb90a15f1345 \
-F grant_type=authorization_code

.venv/bin/python run_page/keep_to_strava_sync.py $KEEP_MOBILE $KEEP_PASSWORD $STRAVA_CLIENT_ID $STRAVA_CLIENT_SECRET $STRAVA_REFRESH_TOKEN --sync-types running
```
3. 更新 github action

4. 更新网站信息

5. 同步代码

```bash
# 1) 检查远端与分支
git status -sb
git remote -v
git branch --show-current

# 2) 拉取所有远端最新
git fetch --all --prune

# 3) 先把 fork(origin) 拉齐到本地（推荐快进）
git pull --ff-only origin master

# 4) 合并上游(upstream)到本地
git merge upstream/master

# 5) 如有冲突：优先保留你自己的“数据/产物文件”
#    （常见：assets/*.svg, src/static/activities.json, assets/running.csv 等）
git checkout --ours -- assets
git checkout --ours -- src/static/activities.json
git checkout --ours -- assets/running.csv

# 6) 处理“deleted by us”的冲突（若这些年份文件你本地本来就删掉了）
git rm -f assets/year_{2012,2013,2014,2015,2016,2017,2018,2019,2020,2021}.svg

# 7) 标记冲突已解决并提交合并
git add assets src/static/activities.json assets/running.csv
git commit -m "Merge upstream/master"

# 8) 推送到你的 fork
git push origin master

# 9) 验证（按本项目 scripts）
pnpm install --frozen-lockfile
pnpm run lint
pnpm run build

# 10) 如果 push 被拒绝（远端有新提交）
git pull --rebase origin master
git push origin master

# 11) 需要强制让本地对齐远端（谨慎，会丢本地未推送提交/改动）
git fetch origin
git reset --hard origin/master
```
