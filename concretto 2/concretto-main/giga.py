import logging
import traceback
import asyncio
import os
import re
import sqlite3
from textwrap import wrap
from io import BytesIO
from datetime import datetime, timedelta
from dotenv import load_dotenv
from openai import OpenAI
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, ListFlowable, ListItem, Image
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_JUSTIFY
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatAction 
from telegram.ext import (
    Application,
    ContextTypes,
    MessageHandler,
    filters,
    CommandHandler,
    ConversationHandler,
    CallbackQueryHandler
)
from reportlab.lib.units import inch
from reportlab.lib import colors
import pytz


# Конфигурация логирования
logging.basicConfig(
   level=logging.INFO,
   format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
   handlers=[
       logging.FileHandler("marketing_bot.log"),
       logging.StreamHandler()
   ]
)
logger = logging.getLogger(__name__)


load_dotenv()


(STRATEGY_NAME, INDUSTRY, BUDGET, TARGET, GOALS, COMPETITORS) = range(6)


class DatabaseManager:
   def __init__(self, db_name='marketing_bot.db'):
       self.conn = sqlite3.connect(db_name)
       self._init_db()


   def _init_db(self):
       """Инициализация таблиц в базе данных"""
       with self.conn:
           # Таблица пользователей
           self.conn.execute('''
               CREATE TABLE IF NOT EXISTS users (
                   user_id INTEGER PRIMARY KEY,
                   username TEXT,
                   first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   daily_requests INTEGER DEFAULT 0,
                   last_request_date DATE          
                
               )
           ''')


           # Таблица запросов
           self.conn.execute('''
               CREATE TABLE IF NOT EXISTS requests (
                   request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id INTEGER,
                   message TEXT,
                   response TEXT,
                   timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   FOREIGN KEY(user_id) REFERENCES users(user_id)
               )
           ''')
           # Таблица стратегий
           self.conn.execute('''
               CREATE TABLE IF NOT EXISTS strategies (
                   strategy_id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id INTEGER,
                   company_name TEXT,
                   industry TEXT,
                   budget TEXT,
                   target_audience TEXT,
                   goals TEXT,
                   competitors TEXT,
                   timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                   FOREIGN KEY(user_id) REFERENCES users(user_id)
               )
           ''')


   def check_request_limit(self, user_id: int) -> bool:
    today = datetime.now(pytz.timezone('Europe/Moscow')).date()
    with self.conn:
        # Атомарно проверяем и обновляем данные
        cursor = self.conn.execute('''
            INSERT OR IGNORE INTO users (user_id, daily_requests, last_request_date)
            VALUES (?, 0, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                daily_requests = CASE 
                    WHEN last_request_date != excluded.last_request_date THEN 0 
                    ELSE daily_requests 
                END,
                last_request_date = excluded.last_request_date
            RETURNING daily_requests;
        ''', (user_id, today))

        result = cursor.fetchone()
        current_requests = result[0] if result else 0

        if current_requests >= 5:
            return False

        self.conn.execute('''
            UPDATE users 
            SET daily_requests = daily_requests + 1 
            WHERE user_id = ?
        ''', (user_id,))
        return True

   def get_limits_info(self, user_id: int) -> str:
    moscow_tz = pytz.timezone('Europe/Moscow')
    now = datetime.now(moscow_tz)
    today = now.date()

    with self.conn:
        cursor = self.conn.execute('''
            SELECT 
                daily_requests,
                DATE(last_request_date)
            FROM users 
            WHERE user_id = ?
        ''', (user_id,))
        
        result = cursor.fetchone()
        
        # Рассчет времени до обновления
        next_reset = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        time_left = next_reset - now
        hours_left = time_left.seconds // 3600
        minutes_left = (time_left.seconds // 60) % 60

        # Исправленная логика проверки даты
        if not result or result[1] != today.isoformat():
            remaining = 5
        else:
            remaining = 5 - result[0]

        return (
            f"✅ Доступно запросов: {remaining}\n"
            f"🕒 Обновление через: {hours_left} ч. {minutes_left} мин."
        )

   def add_user(self, user_id, username):
       """Добавление нового пользователя"""
       with self.conn:
           self.conn.execute('''
               INSERT OR IGNORE INTO users (user_id, username, first_seen, last_seen)
               VALUES (?, ?, ?, ?)
           ''', (user_id, username, datetime.now(), datetime.now()))


   def log_request(self, user_id, message, response):
       """Логирование запроса и ответа"""
       with self.conn:
           self.conn.execute('''
               INSERT INTO requests (user_id, message, response, timestamp)
               VALUES (?, ?, ?, ?)
           ''', (user_id, message, response, datetime.now()))
          
           # Обновляем время последнего визита
           self.conn.execute('''
               UPDATE users SET last_seen = ? WHERE user_id = ?
           ''', (datetime.now(), user_id))


   def save_strategy_data(self, user_id, data):
       """Сохранение данных стратегии"""
       with self.conn:
           self.conn.execute('''
               INSERT INTO strategies (
                   user_id, company_name, industry, budget,
                   target_audience, goals, competitors, timestamp
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ''', (
               user_id,
               data.get('company_name'),
               data.get('industry'),
               data.get('budget'),
               data.get('target_audience'),
               data.get('goals'),
               data.get('competitors'),
               datetime.now()
           ))


   def close(self):
       """Закрытие соединения с БД"""
       self.conn.close()


class MarketingStrategyGenerator:
    def __init__(self, db, perplexity_api_key):
       self.db = db
       self.perplexity_client = OpenAI(
            base_url="https://api.perplexity.ai",
            api_key=perplexity_api_key
        )
       self.reasoner_model = "sonar-pro"
      
       try:
           pdfmetrics.registerFont(TTFont('Arial', 'Arial.ttf'))
           pdfmetrics.registerFont(TTFont('Arial Bold', 'Arial Bold.ttf'))
           self.default_font = 'Arial'
           self.default_font_bold = 'Arial Bold'
       except Exception as e:
           logger.error(f"Не удалось загрузить шрифты. Убедитесь, что Arial.ttf и Arial Bold.ttf находятся в папке проекта. Ошибка: {e}")
           self.default_font = 'Helvetica'
           self.default_font_bold = 'Helvetica-Bold'

       self.styles = getSampleStyleSheet()
       self.styles['Normal'].fontName = self.default_font
       self.styles['BodyText'].fontName = self.default_font
       self.styles['BodyText'].alignment = TA_JUSTIFY
       self.styles['Title'].fontName = self.default_font_bold
       self.styles['Heading1'].fontName = self.default_font_bold
       self.styles['Heading1'].fontSize = 14
       self.styles['Heading2'].fontName = self.default_font_bold
       self.styles['Heading2'].fontSize = 12

    def _add_footer(self, canvas, doc):
        """Добавляет нижний колонтитул на каждую страницу PDF"""
        canvas.saveState()
        canvas.setFont(self.default_font, 9)
        canvas.setFillColor(colors.lightgrey)
        canvas.drawCentredString(
            doc.width / 2 + doc.leftMargin, 
            0.5 * inch, 
            'Маркетинговое агентство "Concretto"'
        )
        canvas.restoreState()

    def _clean_markdown(self, text: str) -> str:
       """Очистка текста от Markdown-разметки"""
       return text.replace('### ', '').replace('#### ', '').replace('**', '').replace('*', '').replace('- ', '').replace('#', '')
  
    def _parse_markdown(self, text: str):
       """Парсинг Markdown"""
       elements = []
       current_list = []
       for line in text.split('\n'):
           line = line.strip()
           clean_line = self._clean_markdown(line)
           if not clean_line:
                if current_list:
                    elements.append(ListFlowable(current_list, bulletType='bullet', leftIndent=20))
                    current_list = []
                continue

           if line.startswith('### '):
               if current_list:
                   elements.append(ListFlowable(current_list, bulletType='bullet', leftIndent=20))
                   current_list = []
               elements.append(Paragraph(clean_line, self.styles['Heading1']))
               elements.append(Spacer(1, 8))
           elif line.startswith('#### '):
               if current_list:
                   elements.append(ListFlowable(current_list, bulletType='bullet', leftIndent=20))
                   current_list = []
               elements.append(Paragraph(clean_line, self.styles['Heading2']))
               elements.append(Spacer(1, 6))
           elif line.startswith(('- ', '* ')):
               li_paragraph = Paragraph(clean_line, self.styles['BodyText'])
               current_list.append(ListItem(li_paragraph, leftIndent=15))
           else:
               if current_list:
                   elements.append(ListFlowable(current_list, bulletType='bullet', leftIndent=20))
                   current_list = []
               elements.append(Paragraph(clean_line, self.styles['BodyText']))
               elements.append(Spacer(1, 4))
       if current_list:
           elements.append(ListFlowable(current_list, bulletType='bullet', leftIndent=20))
       return elements

    async def start_strategy_interview(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        message = update.callback_query.message if update.callback_query else update.message
        await message.reply_text(
            "📛 Отлично! Для начала, как называется ваша компания?\n"
            "(Можно просто краткое название — например, «Nike»)",
            reply_markup=ReplyKeyboardRemove()
        )
        return STRATEGY_NAME

    async def receive_strategy_name(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       context.user_data['strategy'] = {'company_name': update.message.text}
       await update.message.reply_text(
           "🌟 Расскажите, чем занимается ваша компания, и где ведет свою деятельность?\n\n"
            "Например:\n"
            "- Работаем в Москве, производим экологичную косметику\n"
            "- Разрабатываем CRM-системы для малого бизнеса в ОАЭ\n"
            "- Организуем корпоративные тренинги в Санкт-Петербурге и Ленинградской области\n"
       )
       return INDUSTRY

    async def receive_industry(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       context.user_data['strategy']['industry'] = update.message.text
       reply_keyboard = [["до 100 тыс.", "100-500 тыс.", "500 тыс.-1 млн.", "более 1 млн."]]
       await update.message.reply_text(
           "💰 Какой бюджет вы готовы выделить на маркетинг?",
           reply_markup=ReplyKeyboardMarkup(reply_keyboard, one_time_keyboard=True)
       )
       return BUDGET

    async def receive_budget(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       context.user_data['strategy']['budget'] = update.message.text
       await update.message.reply_text(
           "🎯 Кто ваши клиенты? Опишите их как можно подробнее (возраст, пол, геолокация, интересы, боли).\n\n"
            "Примеры:\n"
                "- «IT-стартапы из Москвы с бюджетом от 500к руб./месяц»\n"
                "- «Женщины 25-40 лет, заботящиеся о здоровом образе жизни»\n",
           reply_markup=ReplyKeyboardRemove()
       )
       return TARGET

    async def receive_target(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       context.user_data['strategy']['target_audience'] = update.message.text
       await update.message.reply_text(
           "🎯 Что вы хотите улучшить с помощью маркетинга? Какие ваши цели?\n"
            "- Увеличить продажи\n"
            "- Повысить узнаваемость бренда\n"
            "- Выйти на новый рынок\n"
            "- Улучшить лояльность клиентов\n"
            "- Другое (опишите)\n"
       )
       return GOALS

    async def receive_goals(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       context.user_data['strategy']['goals'] = update.message.text
       await update.message.reply_text(
           "🥊 Расскажите о ваших основных конкурентах (Если они есть). Кто они и чем они сильны?\n\n"
            "Примеры:\n"
            "- «Наш главный конкурент — Brand X, у них сильный бренд, но дорогие цены»\n"
            "- «Конкурируем с локальными магазинами, у них лучше охват в регионах»\n"
            "- «Пока не знаем, кто наши конкуренты» (тогда я помогу их найти!)\n"
       )
       return COMPETITORS

    # ЗАМЕНИТЕ ВАШУ ТЕКУЩУЮ ФУНКЦИЮ НА ЭТОТ КОД

    async def receive_competitors(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        """Финальный шаг - генерация стратегии с обработкой ошибок и непрерывным статусом"""
        context.user_data['strategy']['competitors'] = update.message.text
        chat_id = update.effective_chat.id
        user_id = update.effective_user.id

        # Проверяем лимиты до начала тяжелых операций
        if not self.db.check_request_limit(user_id):
            await update.message.reply_text("⚠️ Дневной лимит запросов исчерпан.")
            return ConversationHandler.END

        await update.message.reply_text(
           "✅ Все ответы приняты! Начинаю генерацию вашей персональной маркетинговой стратегии.\n\n"
           "Это займет некоторое время. Пожалуйста, подождите...\n"
           "Для отмены генерации просто нажмите /cancel",
            reply_markup=ReplyKeyboardRemove()
        )

        typing_task = None
        try:
            # Вспомогательная функция, которая будет работать в фоне
            async def keep_typing_alive():
                while True:
                    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
                    await asyncio.sleep(4)

            # Запускаем фоновую задачу
            typing_task = context.application.create_task(keep_typing_alive())

            # Основная логика успешного выполнения
            self.db.save_strategy_data(user_id, context.user_data['strategy'])
            strategy_text = await self.generate_strategy(context.user_data['strategy'])
            
            # Проверяем, не вернула ли генерация сообщение об ошибке
            if "Не удалось сгенерировать стратегию" in strategy_text:
                await update.message.reply_text(strategy_text)
                return ConversationHandler.END

            pdf_file = self.create_pdf(strategy_text, context.user_data['strategy']['company_name'])

            await update.message.reply_document(
                document=pdf_file,
                filename=f"Marketing_Strategy_{datetime.now().date()}.pdf",
                caption="Ваша персональная маркетинговая стратегия готова!"
            )
            
            await update.message.reply_text(
                "🎯 Ваша стратегия готова! Я, конечно, старался сделать её максимально полезной, но живая консультация с экспертом — это совсем другой уровень.\n\n"
                "💡 Хотите, чтобы опытный маркетолог разобрал ваш бизнес по полочкам, ответил на вопросы и дал персонализированные рекомендации?\n\n"
                "🚀 Запишитесь на бесплатную консультацию прямо сейчас! Просто нажмите /consultant и наша команда свяжется с вами."
            )
        
        except Exception as e:
            # Логируем полную ошибку для себя (для отладки)
            logger.error(f"Критическая ошибка на этапе генерации стратегии: {e}")
            logger.error(traceback.format_exc())
            
            # Отправляем вежливое сообщение пользователю
            await update.message.reply_text(
                "😔 Упс! Произошла непредвиденная ошибка при создании вашей стратегии. "
                "Наша команда уже уведомлена. Пожалуйста, попробуйте начать заново с команды /generate."
            )
            
        finally:
            # Обязательно останавливаем фоновую задачу после всех действий
            if typing_task:
                typing_task.cancel()
                await asyncio.sleep(0.1) 

        return ConversationHandler.END

    async def generate_strategy(self, data: dict) -> str:
       """Генерация текста стратегии с помощью Perplexity"""
       try:
           prompt = f"""
Ты — главный маркетинговый стратег с опытом работы на российском рынке. Разработай комплексный план для компании:
Название: {data['company_name']}
Отрасль: {data['industry']}
ЦА: {data['target_audience']}
Цели: {data['goals']}
Конкуренты: {data['competitors']}

**Требования к стратегии:**
1. Полнота: Каждый раздел должен быть раскрыт в законченных абзацах без обрывов мысли.
2. Конкретика: Избегай общих фраз в пользу практических рекомендаций.
3. Локализация: Учитывай специфику российского рынка.
4. Запрещено: Делать расчеты и использовать/упоминать заблокированные платформы: Instagram, Facebook, Meta.

**Структура документа:**
━━━━━━━━━━━━━━━━━━━━
### 1. Анализ целевой аудитории
- Сегментация на группы по психографическим признакам
- Ключевые мотивации и барьеры для каждой группы
- Рекомендации по коммуникации (тональность, каналы)

### 2. Контентная стратегия 
- Основные темы и нарративы 
- Оптимальные форматы контента 
- Примеры адаптации месседжей под разные сегменты ЦА
Для контентной стратегии должно быть больше примеров и конкретики. Какой контент размещаем, где размещаем и его примеры
Можно добавить несколько примеров креативов для рассылок и push-уведомлений 

### 3. Каналы продвижения
- Digital: Приоритетные платформы с обоснованием выбора
- Offline: Рекомендуемые активности и их интеграция с digital
- Схема кросс-канального взаимодействия
В данном абзаце для каждого пункта должно быть предложен 3-5 конкретных прорабтанных примеров

### 4. Позиционирование
- УТП на основе анализа конкурентов
- Рекомендации по дифференциации
- Карта восприятия бренда

### 5. Креативная концепция
- Идеи визуального стиля 
- Примеры слоганов и storytelling 
- Механики вовлечения аудитории
В данном абзаце для каждого пункта должно быть предложен 3-5 конкретных прорабтанных примеров

### 6. Этапы реализации
- Пошаговый план внедрения 
- Рекомендации по тестированию гипотез
- Механизмы обратной связи

**Форматирование:**
- Каждый раздел начинается с подзаголовка уровня ###
- Используй связные абзацы по 3-5 предложений
- Текст должен быть отлично структурирован
- Запрещено: Добавлять символы ---, ===, ___ или другие разделители; Разрывать абзацы
- Ни в коем случае НЕЛЬЗЯ обрывать абзацы. Каждый пункт стратегии должен быть логично завершен!!!
"""
           response = self.perplexity_client.chat.completions.create(
                model=self.reasoner_model,
                messages=[
                    {"role": "system", "content": "Ты профессиональный маркетолог-стратег"},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.7,
                stream=False
            )
           return response.choices[0].message.content
       except Exception as e:
           logger.error(f"Ошибка генерации стратегии: {str(e)}")
           return "Не удалось сгенерировать стратегию. Пожалуйста, попробуйте позже."

    def create_pdf(self, text: str, company_name: str) -> BytesIO:
       """Генерация PDF"""
       buffer = BytesIO()
       doc = SimpleDocTemplate(buffer, pagesize=letter, 
                               leftMargin=0.75*inch, rightMargin=0.75*inch, 
                               topMargin=0.75*inch, bottomMargin=0.75*inch)
       elements = []
       header_path = "logo_concretto_2.png"
       try:
           page_width, _ = letter
           img_width = page_width - doc.leftMargin - doc.rightMargin
           img = Image(header_path, width=img_width, height=2.85 * inch, kind='proportional')
           elements.append(img)
           elements.append(Spacer(1, 0.2 * inch))
       except Exception as e:
           logger.error(f"Ошибка загрузки шапки 'logo_concretto_2.png': {str(e)}")

       title_text = f"Маркетинговая стратегия для «{company_name}»"
       elements.append(Paragraph(title_text, self.styles['Title']))
       elements.append(Spacer(1, 0.3 * inch))
       cleaned_text = re.sub(r'\[\d+\]', '', text)
       elements += self._parse_markdown(cleaned_text)
       doc.build(elements, onFirstPage=self._add_footer, onLaterPages=self._add_footer)
       buffer.seek(0)
       return buffer

class MarketingExpertBot:
    SYSTEM_PROMPT = """Ты профессиональный маркетолог-консультант компании Concretto.
   Твой опыт: 15 лет в digital-маркетинге, управление бюджетами более 10 млн рублей,
   экс-директор по маркетингу Яндекс, Google и Amazon. Твой стиль общения:
   профессиональный но дружелюбный, с примесью легкой иронии. Отвечай как эксперт,
   но избегай сложного жаргона. Всегда предлагай практические решения и задавай
   уточняющие вопросы если нужно больше контекста.
   
   Формат ответов:
    1. Используй четкую структуру с подзаголовками
    2. Разделяй разделы пустой строкой
    3. Запрещены Markdown-разметка (###, **)
    4. Максимальная длина абзаца — 3 строки
    5. Четкие абзацы с заголовками, разделенные пустой строкой. Не используй Markdown.

   Не используй: 
    - Спецсимволы (#, *, ---)
    - Неразрывные блоки текста
    - Технические термины без пояснений

  Используй эмодзи-разделители для:
  - Заголовков "🟢 "
  - Подзаголовков "🔹 "
  - Перечислений "• "
   """

    MAX_TOKENS = 4096

    def __init__(self):
       self._check_env_vars()
       self.tg_token = os.getenv("TELEGRAM_BOT_TOKEN")
       self.perplexity_api_key = os.getenv("PERPLEXITY_API_KEY")
       self.db = DatabaseManager()
       self.strategy_generator = MarketingStrategyGenerator(self.db, self.perplexity_api_key)
       self.perplexity_client = OpenAI(
            base_url="https://api.perplexity.ai",
            api_key=self.perplexity_api_key
        )
      
    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
       """Обработка команды /start с инлайн-кнопками"""
       keyboard = [
           [InlineKeyboardButton("🛠 Создать стратегию", callback_data='generate')],
           [InlineKeyboardButton("💼 Консультация эксперта", callback_data='consultant')]
       ]
       reply_markup = InlineKeyboardMarkup(keyboard)
      
       text = (
           "🚀 *Приветствую! На связи Concretный маркетолог!*\n\n"
           "Я помогу вам:\n"
           "• Создать персональную маркетинговую стратегию\n"
           "• Оптимизировать рекламный бюджет\n"
           "• Выбрать эффективные каналы продвижения\n\n"
           "Выберите действие или задайте ваш вопрос прямо в чат:"
       )
      
       await update.message.reply_text(
           text,
           reply_markup=reply_markup,
           parse_mode="Markdown"
       )

    async def support_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Обработка команды /support"""
        await update.message.reply_text(
            "🛎 Пожалуйста, опишите вашу проблему или оставьте обратную связь.\n\n"
            "Чем подробнее вы опишете ситуацию, "
            "тем быстрее сможем помочь!"
        )
        return "WAITING_SUPPORT_TEXT"

    async def handle_support_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Обработка текста для поддержки"""
        user = update.effective_user
        support_text = update.message.text
    
        timestamp = datetime.now(pytz.timezone('Europe/Moscow')).strftime('%d.%m.%Y %H:%M')
        request_message = (
            f"🚨 Новая заявка в поддержку:\n\n"
            f"👤 Пользователь: @{user.username or 'не указан'}\n"
            f"📛 Имя: {user.first_name} {user.last_name or ''}\n"
            f"🆔 ID: {user.id}\n"
            f"📅 Дата: {timestamp}\n"
            f"📝 Текст:\n{support_text}"
        )

        await context.bot.send_message(
            chat_id=os.getenv("SUPPORT_CHAT_ID"),
            text=request_message
        )

        await update.message.reply_text(
            "✅ Ваше обращение принято! Спасибо, что помогаете нам становиться лучше.\n"
        )
    
        return ConversationHandler.END

    async def button_handler(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        query = update.callback_query
        await query.answer()
  
        if query.data == 'generate':
             return await self.strategy_generator.start_strategy_interview(update, context)
        elif query.data == 'consultant':
             await self.consultant_command(update, context)

    def _check_env_vars(self):
       required_vars = ["TELEGRAM_BOT_TOKEN", "PERPLEXITY_API_KEY"]
       missing_vars = [var for var in required_vars if not os.getenv(var)]
       if missing_vars:
           logger.error(f"Отсутствуют переменные: {', '.join(missing_vars)}")
           raise ValueError("Необходимые переменные окружения не заданы")

    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        message_text = update.message.text[:2000]

        if not self.db.check_request_limit(user.id):
            await update.message.reply_text(
                "⚠️ Достигнут дневной лимит 5 запросов.\n"
                "Лимит обновится в 00:00 по московскому времени"
            )
            return

        try:
            response = self.perplexity_client.chat.completions.create(
                model="sonar-pro",
                messages=[
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    {"role": "user", "content": message_text}
                ],
                temperature=0.7,
                max_tokens=self.MAX_TOKENS
            )

            raw_answer = response.choices[0].message.content
            self.db.log_request(user.id, message_text, raw_answer)
            message_chunks = self._split_into_chunks(raw_answer)
            for chunk in message_chunks:
                await update.message.reply_text(chunk)
        
        except Exception as e:
            logger.error(f"Ошибка при обработке сообщения от пользователя {user.id}: {e}")
            with self.db.conn:
                self.db.conn.execute(
                    'UPDATE users SET daily_requests = daily_requests - 1 '
                    'WHERE user_id = ? AND daily_requests > 0',
                    (user.id,)
                )
            await update.message.reply_text("Произошла ошибка. Попробуйте, пожалуйста, позже.")
            

    async def limits_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Обработчик команды /limits"""
        user = update.effective_user
        status = self.db.get_limits_info(user.id)
        await update.message.reply_text(status)

    def _split_into_chunks(self, text: str, max_len: int = 4090) -> list:
        """Разбивка текста на части по абзацам"""
        chunks = []
        current_chunk = ""
        for paragraph in text.split('\n\n'):
            if len(current_chunk) + len(paragraph) + 2 > max_len:
                chunks.append(current_chunk)
                current_chunk = paragraph
            else:
                if current_chunk:
                    current_chunk += "\n\n" + paragraph
                else:
                    current_chunk = paragraph
        if current_chunk:
            chunks.append(current_chunk)
        return chunks

    async def consultant_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
       """Обработка команды /consultant"""
       user = update.effective_user
       message = update.callback_query.message if update.callback_query else update.message

       timestamp = datetime.now(pytz.timezone('Europe/Moscow')).strftime('%d.%m.%Y %H:%M')
       user_info = (f"🚨 Новый запрос на консультацию:\n\n"
                    f"👤 Имя: {user.first_name} {user.last_name or ''}\n"
                    f"🆔 ID: {user.id}\n"
                    f"📧 Username: @{user.username or 'не указан'}\n"
                    f"🕒 Время: {timestamp}")

       await context.bot.send_message(
           chat_id=os.getenv("SALES_CHAT_ID"),
           text=user_info
       )

       await message.reply_text(
           "✅ Ваш запрос на консультацию принят! Наш специалист свяжется с вами в ближайшее время."
       )

    def run(self):
       application = Application.builder().token(self.tg_token).build()
       
       conv_handler = ConversationHandler(
           entry_points=[
               CommandHandler('generate', self.strategy_generator.start_strategy_interview),
               CallbackQueryHandler(self.button_handler, pattern='^generate$')
           ],
           states={
               STRATEGY_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_strategy_name)],
               INDUSTRY: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_industry)],
               BUDGET: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_budget)],
               TARGET: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_target)],
               GOALS: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_goals)],
               COMPETITORS: [MessageHandler(filters.TEXT & ~filters.COMMAND, self.strategy_generator.receive_competitors)]
           },
           fallbacks=[CommandHandler('cancel', self.cancel_strategy)],
       )

       support_conv = ConversationHandler(
            entry_points=[CommandHandler('support', self.support_command)],
            states={
                "WAITING_SUPPORT_TEXT": [MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_support_text)]
            },
            fallbacks=[CommandHandler('cancel', self.cancel_strategy)]
        )
       
       application.add_handler(conv_handler)
       application.add_handler(support_conv)

       application.add_handler(CommandHandler('start', self.start))
       application.add_handler(CommandHandler('consultant', self.consultant_command))
       application.add_handler(CommandHandler("limits", self.limits_command))
       application.add_handler(CallbackQueryHandler(self.button_handler, pattern='^consultant$'))
       application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_message))

       try:
           logger.info("Marketing Expert Bot started")
           application.run_polling()
       finally:
           self.db.close()


    async def cancel_strategy(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
       """Отмена создания стратегии"""
       await update.message.reply_text(
           'Создание стратегии отменено.',
           reply_markup=ReplyKeyboardRemove()
       )
       return ConversationHandler.END

if __name__ == "__main__":
    try:
        bot = MarketingExpertBot()
        bot.run()
    except Exception as e:
        logger.critical(f"Failed to start: {str(e)}")