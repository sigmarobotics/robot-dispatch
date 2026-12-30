import logging


def get_logger(name: str) -> logging.Logger:
    """具名 logger。輸出交給 root handler（main.py 的 basicConfig，格式與 stdout
    去向不變）——自己再掛一份 handler 的話，每一行會連 root 那份印兩次。"""
    return logging.getLogger(name)
