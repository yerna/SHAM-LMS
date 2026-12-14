"""Словарь строк интерфейса. Пилот — русский; казахские строки добавляются в KK без изменения шаблонов."""
RU = {
    "app": "SHAM School", "login": "Вход", "logout": "Выйти", "home": "Главная",
    "permits": "Разрешения", "post": "Пост охраны", "incidents": "Инциденты", "trips": "Выезды",
    "lessons": "Мои уроки", "projects": "Проекты", "portfolio": "Портфолио", "catalog": "Конкурсы и объявления",
    "applications": "Сопровождение заявок", "events": "Мероприятия", "directory": "Справочник",
    "imports": "Импорт", "calendar": "Календарь", "tasks": "Задачи", "inbox": "Разобрать", "bookings": "Павильон",
    "presence": "Присутствие", "nurse": "Планы помощи", "hr": "Кадры и допуски", "notifications": "Уведомления",
    "test_mode": "ТЕСТОВЫЙ РЕЖИМ: синтетические данные, имитаторы СКУД, Google Calendar и Telegram",
}
KK = {}


def t(key: str, lang: str = "ru") -> str:
    return (KK if lang == "kk" else RU).get(key) or RU.get(key, key)
