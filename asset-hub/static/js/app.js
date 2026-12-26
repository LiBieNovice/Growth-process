/* 物序 · 资产管理台 — progressive enhancements. No dependencies, CSP-friendly. */
(function () {
  'use strict';

  function ready(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  function formatSize(bytes) {
    if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / 1024 / 1024).toFixed(1) + ' MB';
  }

  ready(function () {
    /* ------------------------------------------------------------ sidebar ---- */
    var body = document.body;
    var toggles = document.querySelectorAll('[data-sidebar-toggle]');
    var closers = document.querySelectorAll('[data-sidebar-close]');

    function closeSidebar() {
      body.classList.remove('sidebar-open');
      toggles.forEach(function (btn) { btn.setAttribute('aria-expanded', 'false'); });
    }

    toggles.forEach(function (btn) {
      btn.setAttribute('aria-expanded', 'false');
      btn.addEventListener('click', function () {
        var open = body.classList.toggle('sidebar-open');
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    });
    closers.forEach(function (el) { el.addEventListener('click', closeSidebar); });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && body.classList.contains('sidebar-open')) closeSidebar();
    });
    window.addEventListener('resize', function () {
      if (window.innerWidth > 980) closeSidebar();
    });

    /* --------------------------------------------------------------- date ---- */
    var today = document.querySelector('[data-today]');
    if (today) {
      try {
        var now = new Date();
        today.textContent = new Intl.DateTimeFormat('zh-CN', {
          year: 'numeric', month: 'long', day: 'numeric', weekday: 'long'
        }).format(now);
      } catch (err) {
        today.textContent = new Date().toLocaleDateString();
      }
    }

    /* -------------------------------------------------------------- flash ---- */
    var flashes = document.querySelectorAll('.flash');
    flashes.forEach(function (flash) {
      var timer = null;
      function dismiss() {
        if (!flash.isConnected) return;
        flash.style.transition = 'opacity .18s ease, transform .18s ease';
        flash.style.opacity = '0';
        flash.style.transform = 'translateY(-4px)';
        window.setTimeout(function () { flash.remove(); }, 190);
      }
      var close = flash.querySelector('[data-dismiss]');
      if (close) close.addEventListener('click', dismiss);
      if (flash.classList.contains('flash-success') || flash.classList.contains('flash-info')) {
        timer = window.setTimeout(dismiss, 9000);
        flash.addEventListener('mouseenter', function () { window.clearTimeout(timer); });
        flash.addEventListener('focusin', function () { window.clearTimeout(timer); });
      }
    });

    /* -------------------------------------------------- show / hide password -- */
    document.querySelectorAll('[data-password-toggle]').forEach(function (btn) {
      var target = document.querySelector(btn.getAttribute('data-password-toggle'));
      if (!target) return;
      btn.addEventListener('click', function () {
        var reveal = target.type === 'password';
        target.type = reveal ? 'text' : 'password';
        btn.textContent = reveal ? '隐藏' : '显示';
        btn.setAttribute('aria-label', reveal ? '隐藏密码' : '显示密码');
        btn.setAttribute('aria-pressed', reveal ? 'true' : 'false');
        target.focus();
      });
    });

    /* ---------------------------------------------------------- collapsible --- */
    document.querySelectorAll('[data-collapsible-toggle]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var parent = btn.closest('[data-collapsible]');
        if (!parent) return;
        var open = parent.classList.toggle('open');
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    });

    /* ----------------------------------------- directory mode / dynamic fields -- */
    document.querySelectorAll('form[data-directory-form]').forEach(function (form) {
      var controlled = form.querySelectorAll('[data-mode-field="copy"]');
      function syncMode() {
        var checked = form.querySelector('input[name="mode"]:checked');
        var isCopy = !checked || checked.value === 'copy';
        controlled.forEach(function (field) {
          field.hidden = !isCopy;
          field.querySelectorAll('input, select, textarea').forEach(function (control) {
            control.disabled = !isCopy;
            if (control.name === 'output_dir') control.required = isCopy;
          });
        });
      }
      form.addEventListener('change', function (event) {
        if (event.target && event.target.name === 'mode') syncMode();
      });
      syncMode();
    });

    /* ------------------------------------------------------------ dropzones --- */
    document.querySelectorAll('[data-dropzone]').forEach(function (zone) {
      var input = zone.querySelector('[data-file-input]');
      if (!input) return;
      var label = zone.querySelector('[data-file-label]');
      var hint = zone.querySelector('[data-file-hint]');
      var list = document.querySelector('[data-selected-files]');
      var defaultLabel = label ? label.textContent : '';
      var defaultHint = hint ? hint.textContent : '';
      var multiple = input.multiple || input.hasAttribute('data-file-multiple');

      ['dragenter', 'dragover'].forEach(function (name) {
        zone.addEventListener(name, function (event) {
          event.preventDefault();
          zone.classList.add('is-dragover');
        });
      });
      ['dragleave', 'drop'].forEach(function (name) {
        zone.addEventListener(name, function () { zone.classList.remove('is-dragover'); });
      });

      function render() {
        var files = Array.prototype.slice.call(input.files || []);
        zone.classList.toggle('has-file', files.length > 0);
        if (!files.length) {
          if (label) label.textContent = defaultLabel;
          if (hint) hint.textContent = defaultHint;
          if (list) { list.hidden = true; list.innerHTML = ''; }
          return;
        }
        var total = files.reduce(function (sum, file) { return sum + file.size; }, 0);
        if (multiple) {
          if (label) label.textContent = '已选择 ' + files.length + ' 张图片';
          if (hint) hint.textContent = '共 ' + formatSize(total) + ' · 点击可重新选择';
          if (list) {
            list.hidden = false;
            list.innerHTML = '';
            var heading = document.createElement('h4');
            var title = document.createElement('span');
            title.textContent = '待上传清单';
            var count = document.createElement('span');
            count.textContent = '共 ' + files.length + ' 个文件';
            heading.appendChild(title);
            heading.appendChild(count);
            list.appendChild(heading);
            files.slice(0, 6).forEach(function (file) {
              var row = document.createElement('div');
              row.className = 'sel-file';
              var name = document.createElement('span');
              name.textContent = file.name;
              var size = document.createElement('span');
              size.textContent = formatSize(file.size);
              row.appendChild(name);
              row.appendChild(size);
              list.appendChild(row);
            });
            if (files.length > 6) {
              var more = document.createElement('div');
              more.className = 'sel-more';
              more.textContent = '另有 ' + (files.length - 6) + ' 个文件';
              list.appendChild(more);
            }
          }
        } else {
          if (label) label.textContent = files[0].name;
          if (hint) hint.textContent = formatSize(total) + ' · 点击可更换文件';
        }
      }
      input.addEventListener('change', render);
    });

    /* -------------------------------------------- confirmations / busy state -- */
    document.querySelectorAll('form[data-confirm]').forEach(function (form) {
      form.addEventListener('submit', function (event) {
        var message = form.getAttribute('data-confirm') || '确定要继续吗？';
        if (!window.confirm(message)) {
          event.preventDefault();
          return;
        }
        var button = form.querySelector('button[type="submit"]');
        if (button) {
          window.setTimeout(function () {
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
          }, 0);
        }
      });
    });

    document.querySelectorAll('form[id="import-form"], form[data-upload-form], form[data-busy-form]').forEach(function (form) {
      form.addEventListener('submit', function (event) {
        if (event.defaultPrevented) return;
        var button = form.querySelector('button[type="submit"]');
        if (button) {
          window.setTimeout(function () {
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
            var text = button.querySelector('[data-busy-text]');
            if (text) {
              if (!text.hasAttribute('data-idle-text')) {
                text.setAttribute('data-idle-text', text.textContent);
              }
              text.textContent = '正在处理…';
            }
          }, 0);
        }
      });
    });

    // Returning via browser back/forward cache must restore usable controls.
    window.addEventListener('pageshow', function () {
      document.querySelectorAll('button[disabled][aria-busy="true"]').forEach(function (btn) {
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        var text = btn.querySelector('[data-busy-text]');
        if (text) text.textContent = text.getAttribute('data-idle-text') || '开始导入';
      });
    });

    /* ------------------------------------------------------ directory picker -- */
    var picker = document.querySelector('[data-dir-picker]');
    if (picker) {
      var pickerList = picker.querySelector('[data-picker-list]');
      var pickerCurrent = picker.querySelector('[data-picker-current]');
      var pickerUp = picker.querySelector('[data-picker-up]');
      var pickerChoose = picker.querySelector('[data-picker-choose]');
      var pickerClose = picker.querySelector('[data-picker-close]');
      var pickerCancel = picker.querySelector('[data-picker-cancel]');
      var pickerTarget = null;
      var pickerLastTrigger = null;
      var pickerParent = null;
      var pickerPath = '';

      function closePicker() {
        picker.hidden = true;
        if (pickerLastTrigger && typeof pickerLastTrigger.focus === 'function') pickerLastTrigger.focus();
      }

      function setPickerMessage(text) {
        pickerList.innerHTML = '';
        var msg = document.createElement('div');
        msg.className = 'dir-picker-empty';
        msg.textContent = text;
        pickerList.appendChild(msg);
      }

      function dirIcon() {
        var wrap = document.createElement('span');
        wrap.setAttribute('aria-hidden', 'true');
        wrap.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" width="20" height="20"><path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z" stroke-linejoin="round"/></svg>';
        return wrap;
      }

      function loadPicker(path) {
        pickerChoose.disabled = true;
        pickerUp.disabled = true;
        setPickerMessage('正在读取文件夹…');
        fetch('/api/directories/browse?path=' + encodeURIComponent(path || ''), {
          credentials: 'same-origin', headers: { 'Accept': 'application/json' }
        }).then(function (res) {
          return res.json().then(function (data) { return { ok: res.ok, data: data || {} }; });
        }).then(function (result) {
          if (picker.hidden) return;
          if (!result.ok || !result.data.ok) throw new Error(result.data.error || '无法读取该文件夹');
          var data = result.data;
          pickerPath = data.path || '';
          pickerParent = data.parent || null;
          pickerCurrent.textContent = pickerPath || '磁盘 / 根目录';
          pickerUp.disabled = !pickerParent;
          pickerChoose.disabled = !pickerPath;
          pickerList.innerHTML = '';
          if (!data.directories || !data.directories.length) {
            setPickerMessage(pickerPath ? '这个文件夹里没有子文件夹，可直接点击“选择当前文件夹”。' : '没有可显示的文件夹。');
            return;
          }
          data.directories.forEach(function (item) {
            var option = document.createElement('button');
            option.type = 'button';
            option.className = 'dir-picker-option';
            option.title = item.path;
            option.appendChild(dirIcon());
            var label = document.createElement('span');
            label.textContent = item.name;
            option.appendChild(label);
            option.addEventListener('click', function () { loadPicker(item.path); });
            pickerList.appendChild(option);
          });
        }).catch(function (error) {
          if (picker.hidden) return;
          pickerPath = '';
          pickerParent = null;
          pickerCurrent.textContent = '无法打开所选路径';
          pickerUp.disabled = true;
          pickerChoose.disabled = true;
          setPickerMessage(error.message || '无法读取这个文件夹。');
          var retry = document.createElement('button');
          retry.type = 'button';
          retry.className = 'btn btn-outline btn-sm';
          retry.textContent = '返回磁盘 / 根目录';
          retry.addEventListener('click', function () { loadPicker(''); });
          pickerList.appendChild(retry);
        });
      }

      function openPicker(input, trigger) {
        pickerTarget = input;
        pickerLastTrigger = trigger || null;
        picker.hidden = false;
        loadPicker((input.value || '').trim());
      }

      document.querySelectorAll('[data-browse-target]').forEach(function (btn) {
        btn.addEventListener('click', function () {
          var input = document.getElementById(btn.getAttribute('data-browse-target'));
          if (input) openPicker(input, btn);
        });
      });
      pickerUp.addEventListener('click', function () { if (pickerParent) loadPicker(pickerParent); });
      pickerChoose.addEventListener('click', function () {
        if (!pickerPath || !pickerTarget) return;
        pickerTarget.value = pickerPath;
        pickerTarget.dispatchEvent(new Event('input', { bubbles: true }));
        pickerTarget.dispatchEvent(new Event('change', { bubbles: true }));
        closePicker();
        pickerTarget.focus();
      });
      pickerClose.addEventListener('click', closePicker);
      pickerCancel.addEventListener('click', closePicker);
      picker.addEventListener('click', function (event) { if (event.target === picker) closePicker(); });
      document.addEventListener('keydown', function (event) {
        if (event.key === 'Escape' && !picker.hidden) closePicker();
      });
    }
  });
})();
