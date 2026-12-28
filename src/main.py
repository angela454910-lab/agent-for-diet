from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import router

# 密钥只从 .env 读取，源码里不出现任何真实密钥
load_dotenv()

app = FastAPI(title="个性化减脂饮食规划 Agent", version="0.2.0")

# 跨域：只放行本地 Vite 开发服务器，将来线上域名要在这里加
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
