export function galleryDateRange(fromValue = '', toValue = '') {
  const from = fromValue.trim();
  const to = toValue.trim();
  if (!from && !to) return { date_from: '', date_to: '' };
  if (!from || !to) throw new Error('Choose both From and To dates.');
  if (!/^\d{4}-\d{2}-\d{2}$/.test(from) || !/^\d{4}-\d{2}-\d{2}$/.test(to)) {
    throw new Error('Choose complete From and To dates.');
  }
  if (from > to) throw new Error('From date must not be after To date.');
  return { date_from: from, date_to: to };
}

export function localDateValue(date) {
  const offset = date.getTimezoneOffset() * 60000;
  return new Date(date.getTime() - offset).toISOString().slice(0, 10);
}

export function galleryDatePreset(name, now = new Date()) {
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  if (name === 'this-month') {
    return {
      from: localDateValue(new Date(today.getFullYear(), today.getMonth(), 1)),
      to: localDateValue(new Date(today.getFullYear(), today.getMonth() + 1, 0)),
    };
  }
  if (name === 'this-year') {
    return {
      from: localDateValue(new Date(today.getFullYear(), 0, 1)),
      to: localDateValue(new Date(today.getFullYear(), 11, 31)),
    };
  }
  if (name === 'last-30') {
    const from = new Date(today);
    from.setDate(from.getDate() - 29);
    return { from: localDateValue(from), to: localDateValue(today) };
  }
  throw new Error(`Unknown gallery date preset: ${name}`);
}
