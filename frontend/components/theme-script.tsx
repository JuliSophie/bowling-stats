export default function ThemeScript() {
  const code = `
(function () {
  var storageKey = 'bowling-theme';
  var media = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
  var root = document.documentElement;
  var storage;

  try {
    storage = window.localStorage;
  } catch (_) {
    // The browser may block storage. The theme still works for this page.
  }

  function readSavedTheme() {
    try {
      var theme = storage && storage.getItem(storageKey);
      return theme === 'light' || theme === 'dark' ? theme : null;
    } catch (_) {
      return null;
    }
  }

  var selectedTheme = readSavedTheme();

  function applyTheme() {
    var theme = selectedTheme || (media && media.matches ? 'dark' : 'light');
    root.dataset.theme = theme;
    root.style.colorScheme = theme;
  }

  applyTheme();
  if (media && media.addEventListener) {
    media.addEventListener('change', applyTheme);
  } else if (media && media.addListener) {
    media.addListener(applyTheme);
  }

  window.addEventListener('storage', function (event) {
    if (event.storageArea === storage && (event.key === storageKey || event.key === null)) {
      selectedTheme = readSavedTheme();
      applyTheme();
    }
  });

  window.addEventListener('bowling:toggle-theme', function () {
    selectedTheme = root.dataset.theme === 'dark' ? 'light' : 'dark';
    try {
      if (storage) storage.setItem(storageKey, selectedTheme);
    } catch (_) {
      // Keep the immediate choice even if persistence fails.
    }
    applyTheme();
  });
})();`;

  return <script dangerouslySetInnerHTML={{ __html: code }} />;
}
