from scripts.settings import ask, require_key, show

if __name__ == "__main__":
    require_key()
    show(ask([{"role": "user", "content": "请用一句中文介绍自己。"}]).content)
