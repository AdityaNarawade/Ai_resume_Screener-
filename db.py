import os
import mysql.connector
from mysql.connector import Error
from dotenv import load_dotenv

load_dotenv()

def get_connection():
    try:
        return mysql.connector.connect(
            host=os.getenv("DB_HOST", "127.0.0.1"),
            user=os.getenv("DB_USER", "root"),
            password=os.getenv("DB_PASSWORD", "Aditya@3120"),
            database=os.getenv("DB_NAME", "talentrank_db"),
            port=int(os.getenv("DB_PORT", "3306")),
            connection_timeout=8
        )
    except Error as error:
        print("MySQL Connection Error:", error)
        return None
