// Міст між Telegram-ботом і Google Календарем. Вставити на script.google.com → Deploy → Web app
// (Execute as: Me, Who has access: Anyone). Віддає боту лише зайняті проміжки, без назв подій.
const KEY = 'ВСТАВТЕ_КЛЮЧ';       // той самий, що CALENDAR_KEY на Railway. Не зберігати в репозиторії: він публічний
const WORK_CALENDAR = 'Робота';   // сюди бот додає підтверджені записи

function calendars_() {
  const work = CalendarApp.getCalendarsByName(WORK_CALENDAR);
  if (!work.length) throw new Error('Не знайдено календар ' + WORK_CALENDAR);
  return [work[0], CalendarApp.getDefaultCalendar()];
}

function busy_(start, end) {
  const out = [];
  calendars_().forEach(function (cal) {
    cal.getEvents(start, end).forEach(function (e) {
      if (e.getTransparency() === CalendarApp.EventTransparency.TRANSPARENT) return;  // «Вільний»
      if (e.getMyStatus() === CalendarApp.GuestStatus.NO) return;                     // відхилені запрошення
      out.push([e.getStartTime().getTime(), e.getEndTime().getTime()]);
    });
  });
  return out;
}

function doPost(e) {
  let result;
  try {
    const d = JSON.parse(e.postData.contents);
    if (d.key !== KEY) throw new Error('Невірний ключ');
    const start = new Date(d.start), end = new Date(d.end);
    if (d.action === 'busy') {
      result = { busy: busy_(start, end) };
    } else if (d.action === 'add') {
      if (!d.force && busy_(start, end).length) {
        result = { conflict: true };
      } else {
        const event = calendars_()[0].createEvent(d.title, start, end, { location: d.location, description: d.description });
        event.addPopupReminder(60);
        result = { ok: true };
      }
    } else {
      throw new Error('Невідома дія');
    }
  } catch (err) {
    result = { error: String(err.message || err) };
  }
  return ContentService.createTextOutput(JSON.stringify(result)).setMimeType(ContentService.MimeType.JSON);
}

// Запустити один раз вручну (Run), щоб дати доступ до календаря
function check() {
  const now = new Date();
  Logger.log('Працює. Зайнятих проміжків на 14 днів: ' + busy_(now, new Date(now.getTime() + 14 * 864e5)).length);
}
