// Vitest runs the existing suite in Korean, so tests that assert Korean text keep passing unchanged.
// English behaviour is covered by tests that call setLocaleForTest('en').
window.localStorage.setItem('gdp.locale', 'ko');
