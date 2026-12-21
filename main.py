# Точка входа для хостингов (Bothost и др.), которые ищут сначала main.py.
# Вся логика в server.py — здесь просто запускаем его.
from server import main

if __name__ == '__main__':
    main()
