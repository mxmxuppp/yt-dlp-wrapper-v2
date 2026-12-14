/**
 * yt-dlp-wrapper v2: True Console Aesthetic Frontend Controller
 * - Strict YouTube & YouTube Music only (zero Instagram)
 * - Explicit parent-hierarchy navigation (no broken screenHistory)
 * - Honest scrape cancellation + active download guard
 * - Zero alert(): uses built-in #toast-banner
 */
(function () {
  'use strict';

  const appState = {
    proxy: {},
    cookies: {},
    current_dir: '',
    quick_folders: [],
    quickFolderInputOpen: false,
    config: {},
    optionsMap: {},
    currentSummary: null,
    defaultOptionIdx: 1,
    selectedOptionIdx: 1,
    spinnerTimer: null,
    spinnerFrames: ['/', '-', '\\', '|'],
    spinnerIdx: 0,
    lastFilepath: '',
    pingInterval: null,
    pingInFlight: false,
    proxyStateCache: null,
    proxyFilterPresets: null,
    editingCustomProfileId: null,
    editingCustomProfileName: '',
    editingFiltersProfileId: null,
    editingFiltersProfileName: '',
    syncingProfileLabel: '',
    activePromptCallback: null,
    activeConfirmYes: null,
    activeConfirmNo: null,
    activeScrapeSeq: 0,
    activeDownloadId: null,
    isDownloading: false,
    toastTimer: null,
    activeScreenAnim: null,
    thumbReqSeq: 0,
    autoCloseTimer: null,
    autoCloseRemaining: 0,
    templateEditorType: 'audio',
    downloadSettingsCache: null,
    historyEntries: [],
    historyFilter: 'all',
    historyQuery: '',
    shortcutsReqSeq: 0,
    browsersReqSeq: 0,
    isPatchingShortcut: false,
    isPinningBrowser: false,
  };

  const el = {
    badgeProxy: document.getElementById('badge-proxy'),
    badgeYt: document.getElementById('badge-yt'),
    quickFoldersBar: document.getElementById('quick-folders-bar'),
    quickFoldersList: document.getElementById('quick-folders-list'),
    quickFolderAddWrap: document.getElementById('quick-folder-add-wrap'),
    quickFolderInput: document.getElementById('quick-folder-input'),
    btnQuickFolderBrowse: document.getElementById('btn-quick-folder-browse'),
    btnQuickFolderAdd: document.getElementById('btn-quick-folder-add'),
    toastBanner: document.getElementById('toast-banner'),
    currentDir: document.getElementById('current-dir-display'),
    btnChangeDir: document.getElementById('btn-change-dir'),
    subscreenNavBar: document.getElementById('subscreen-nav-bar'),

    screenInput: document.getElementById('screen-input'),
    screenScraping: document.getElementById('screen-scraping'),
    screenFormat: document.getElementById('screen-format'),
    screenDownloading: document.getElementById('screen-downloading'),
    screenComplete: document.getElementById('screen-complete'),
    screenError: document.getElementById('screen-error'),
    screenHistory: document.getElementById('screen-history'),
    screenSettingsHub: document.getElementById('screen-settings-hub'),
    screenSettingsPostprocess: document.getElementById('screen-settings-postprocess'),
    screenSettingsDownload: document.getElementById('screen-settings-download'),
    screenSettingsTemplate: document.getElementById('screen-settings-template'),
    screenSettingsProxy: document.getElementById('screen-settings-proxy'),
    screenSettingsCustomProxies: document.getElementById('screen-settings-custom-proxies'),
    screenSettingsProxyFilters: document.getElementById('screen-settings-proxy-filters'),
    screenSettingsProxyProfiles: document.getElementById('screen-settings-proxy-profiles'),
    screenSettingsCookhook: document.getElementById('screen-settings-cookhook'),
    screenSettingsShortcuts: document.getElementById('screen-settings-shortcuts'),
    screenSettingsBrowsers: document.getElementById('screen-settings-browsers'),
    screenSettingsWinint: document.getElementById('screen-settings-winint'),
    screenSettingsUpdates: document.getElementById('screen-settings-updates'),

    urlInput: document.getElementById('url-input'),
    btnPaste: document.getElementById('btn-paste'),
    btnSubmit: document.getElementById('btn-submit'),
    activeDlBanner: document.getElementById('active-dl-banner'),
    btnReturnDl: document.getElementById('btn-return-dl'),
    hintSettings: document.getElementById('hint-settings'),
    hintCookhook: document.getElementById('hint-cookhook'),
    hintProxy: document.getElementById('hint-proxy'),
    hintDir: document.getElementById('hint-dir'),
    hintHistory: document.getElementById('hint-history'),

    historyCount: document.getElementById('history-count'),
    btnHistoryClear: document.getElementById('btn-history-clear'),
    historyFilters: document.getElementById('history-filters'),
    historySearchInput: document.getElementById('history-search-input'),
    historyListContainer: document.getElementById('history-list-container'),

    btnCancelScrape: document.getElementById('btn-cancel-scrape'),

    mediaThumbBox: document.getElementById('media-thumb-box'),
    mediaCardThumb: document.getElementById('media-card-thumb'),
    mediaThumbDuration: document.getElementById('media-thumb-duration'),
    mediaCardTitle: document.getElementById('media-card-title'),
    mediaCardMeta: document.getElementById('media-card-meta'),
    mediaTrimmer: document.getElementById('media-trimmer'),
    trimStage: document.getElementById('trim-stage'),
    trimPillsLayer: document.getElementById('trim-pills-layer'),
    trimPillStartWrap: document.getElementById('trim-pill-start-wrap'),
    trimPillEndWrap: document.getElementById('trim-pill-end-wrap'),
    trimPillStart: document.getElementById('trim-pill-start'),
    trimPillEnd: document.getElementById('trim-pill-end'),
    trimInputStart: document.getElementById('trim-input-start'),
    trimInputEnd: document.getElementById('trim-input-end'),
    trimTrackWrap: document.getElementById('trim-track-wrap'),
    trimTrackRail: document.getElementById('trim-track-rail'),
    trimChaptersLayer: document.getElementById('trim-chapters-layer'),
    trimSbLayer: document.getElementById('trim-sb-layer'),
    trimMaskLeft: document.getElementById('trim-mask-left'),
    trimMaskRight: document.getElementById('trim-mask-right'),
    trimSelectionBar: document.getElementById('trim-selection-bar'),
    trimSnapGuide: document.getElementById('trim-snap-guide'),
    trimHandleStart: document.getElementById('trim-handle-start'),
    trimHandleEnd: document.getElementById('trim-handle-end'),
    trimMetaBar: document.getElementById('trim-meta-bar'),
    trimRangeSummary: document.getElementById('trim-range-summary'),
    btnTrimSbToggle: document.getElementById('btn-trim-sb-toggle'),
    btnTrimReset: document.getElementById('btn-trim-reset'),
    trimTooltip: document.getElementById('trim-tooltip'),
    formatOptionsContainer: document.getElementById('format-options-container'),
    formatChoiceInput: document.getElementById('format-choice-input'),
    formatPromptRange: document.getElementById('format-prompt-range'),
    btnFormatSubmit: document.getElementById('btn-format-submit'),
    btnFormatCancel: document.getElementById('btn-format-cancel'),

    downloadingFormatLabel: document.getElementById('downloading-format-label'),
    barFill: document.getElementById('bar-fill'),
    barEmpty: document.getElementById('bar-empty'),
    barPercent: document.getElementById('bar-percent'),
    barSpeed: document.getElementById('bar-speed'),
    barEta: document.getElementById('bar-eta'),
    barStep: document.getElementById('bar-step'),
    btnCancelDownload: document.getElementById('btn-cancel-download'),

    completeElapsed: document.getElementById('complete-elapsed'),
    completeFilepath: document.getElementById('complete-filepath'),
    completeAutoCloseBar: document.getElementById('complete-auto-close-bar'),
    completeAutoCloseText: document.getElementById('complete-auto-close-text'),
    btnCancelAutoClose: document.getElementById('btn-cancel-auto-close'),
    btnCopyFile: document.getElementById('btn-copy-file'),
    btnOpenFolder: document.getElementById('btn-open-folder'),
    btnOpenFile: document.getElementById('btn-open-file'),
    btnAgain: document.getElementById('btn-again'),

    errorText: document.getElementById('error-text-display'),
    btnErrorBack: document.getElementById('btn-error-back'),

    hubDescPostprocess: document.getElementById('hub-desc-postprocess'),
    hubDescDownload: document.getElementById('hub-desc-download'),
    hubDescProxy: document.getElementById('hub-desc-proxy'),
    hubDescCookhook: document.getElementById('hub-desc-cookhook'),
    hubDescWinint: document.getElementById('hub-desc-winint'),
    hubDescUpdates: document.getElementById('hub-desc-updates'),

    btnPpEmbedThumb: document.getElementById('btn-pp-embed-thumb'),
    btnPpCropCover: document.getElementById('btn-pp-crop-cover'),
    btnPpEmbedMeta: document.getElementById('btn-pp-embed-meta'),
    btnPpDownloadSubs: document.getElementById('btn-pp-download-subs'),
    valPpSubLangs: document.getElementById('val-pp-sub-langs'),

    valDlVideoFmt: document.getElementById('val-dl-video-fmt'),
    valDlAudioCodec: document.getElementById('val-dl-audio-codec'),
    valDlAudioFmt: document.getElementById('val-dl-audio-fmt'),
    valDlMp3Quality: document.getElementById('val-dl-mp3-quality'),
    btnDlNoOverwrites: document.getElementById('btn-dl-no-overwrites'),
    valDlFragments: document.getElementById('val-dl-fragments'),
    valDlTmplAudio: document.getElementById('val-dl-tmpl-audio'),
    valDlTmplVideo: document.getElementById('val-dl-tmpl-video'),
    btnDlCopyClip: document.getElementById('btn-dl-copy-clip'),
    sliderDlAutoClose: document.getElementById('slider-dl-auto-close'),
    autoCloseTicks: document.getElementById('auto-close-ticks'),
    valDlAutoClose: document.getElementById('val-dl-auto-close'),

    tmplEditorTitle: document.getElementById('tmpl-editor-title'),
    tmplPresetsList: document.getElementById('tmpl-presets-list'),
    tmplEditorInput: document.getElementById('tmpl-editor-input'),
    tmplEditorExt: document.getElementById('tmpl-editor-ext'),
    tmplEditorPreview: document.getElementById('tmpl-editor-preview'),
    tmplTagButtons: document.getElementById('tmpl-tag-buttons'),
    btnTmplSave: document.getElementById('btn-tmpl-save'),
    btnTmplDefault: document.getElementById('btn-tmpl-default'),
    btnTmplClear: document.getElementById('btn-tmpl-clear'),

    proxyStatusProcess: document.getElementById('proxy-status-process'),
    btnPxOpenProfiles: document.getElementById('btn-px-open-profiles'),
    proxyStatusNode: document.getElementById('proxy-status-node'),
    proxyStatusPool: document.getElementById('proxy-status-pool'),
    proxyStatusSub: document.getElementById('proxy-status-sub'),
    proxyPingsDisplay: document.getElementById('proxy-pings-display'),
    proxyStatusShared: document.getElementById('proxy-status-shared'),
    btnRotateShared: document.getElementById('btn-rotate-shared'),
    btnCopySharedHttp: document.getElementById('btn-copy-shared-http'),
    btnCopySharedSocks: document.getElementById('btn-copy-shared-socks'),
    proxySyncIndicator: document.getElementById('proxy-sync-indicator'),
    btnPxToggle: document.getElementById('btn-px-toggle'),
    btnPxSharedToggle: document.getElementById('btn-px-shared-toggle'),
    btnPxSharedPort: document.getElementById('btn-px-shared-port'),
    btnDirectYt: document.getElementById('btn-direct-yt'),
    btnDirectYtm: document.getElementById('btn-direct-ytm'),
    valPxLastSync: document.getElementById('val-px-last-sync'),
    valPxFiltersSummary: document.getElementById('val-px-filters-summary'),
    valPxProfilesSummary: document.getElementById('val-px-profiles-summary'),
    rowPxCancelSync: document.getElementById('row-px-cancel-sync'),

    pxfActiveNode: document.getElementById('pxf-active-node'),
    btnPxfPresetBase: document.getElementById('btn-pxf-preset-base'),
    btnPxfPresetYtm403: document.getElementById('btn-pxf-preset-ytm403'),
    btnPxfPresetStrict: document.getElementById('btn-pxf-preset-strict'),
    btnPxfYtPing: document.getElementById('btn-pxf-yt-ping'),
    btnPxfYtmPing: document.getElementById('btn-pxf-ytm-ping'),
    btnPxfExcludeHost: document.getElementById('btn-pxf-exclude-host'),
    valPxfMaxLatency: document.getElementById('val-pxf-max-latency'),
    btnPxfMeasureSpeed: document.getElementById('btn-pxf-measure-speed'),
    btnPxfYtmNext: document.getElementById('btn-pxf-ytm-next'),
    btnPxfYtmSong: document.getElementById('btn-pxf-ytm-song'),
    btnPxfYtmVideoplayback: document.getElementById('btn-pxf-ytm-videoplayback'),
    btnPxfYtmRegion: document.getElementById('btn-pxf-ytm-region'),
    btnPxfYtmBrowse: document.getElementById('btn-pxf-ytm-browse'),
    btnPxfTest: document.getElementById('btn-pxf-test'),
    btnPxfTestShared: document.getElementById('btn-pxf-test-shared'),
    btnPxfSync: document.getElementById('btn-pxf-sync'),
    btnPxfReset: document.getElementById('btn-pxf-reset'),

    pxpActiveLabel: document.getElementById('pxp-active-label'),
    pxpSharedLabel: document.getElementById('pxp-shared-label'),
    proxyProfilesList: document.getElementById('proxy-profiles-list'),
    btnPxpNewUrl: document.getElementById('btn-pxp-new-url'),
    btnPxpNewCustom: document.getElementById('btn-pxp-new-custom'),
    btnPxpSharedSame: document.getElementById('btn-pxp-shared-same'),

    customProxiesTitle: document.getElementById('custom-proxies-title'),
    customProxiesTextarea: document.getElementById('custom-proxies-textarea'),
    btnCustomPxSave: document.getElementById('btn-custom-px-save'),
    btnCustomPxImport: document.getElementById('btn-custom-px-import'),
    btnCustomPxUrlMode: document.getElementById('btn-custom-px-url-mode'),

    ckStatusYt: document.getElementById('ck-status-yt'),
    ckStatusPinned: document.getElementById('ck-status-pinned'),
    ckStatusCdp: document.getElementById('ck-status-cdp'),
    ckStatusSession: document.getElementById('ck-status-session'),
    cookhookLogItems: document.getElementById('cookhook-log-items'),
    cookhookAccountCard: document.getElementById('cookhook-account-card'),
    btnAccountCardClose: document.getElementById('btn-account-card-close'),
    ckAccountLoading: document.getElementById('ck-account-loading'),
    ckAccountBody: document.getElementById('ck-account-body'),
    ckAccountAvatarImg: document.getElementById('ck-account-avatar-img'),
    ckAccountAvatarPlaceholder: document.getElementById('ck-account-avatar-placeholder'),
    ckAccountName: document.getElementById('ck-account-name'),
    ckAccountBadgePremium: document.getElementById('ck-account-badge-premium'),
    ckAccountHandle: document.getElementById('ck-account-handle'),
    ckAccountEmail: document.getElementById('ck-account-email'),
    ckAccountCookiesCount: document.getElementById('ck-account-cookies-count'),
    ckAccountExpiry: document.getElementById('ck-account-expiry'),
    ckAccountSource: document.getElementById('ck-account-source'),
    btnCkRetryRestart: document.getElementById('btn-ck-retry-restart'),

    shortcutsListContainer: document.getElementById('shortcuts-list-container'),
    btnShortcutsPatchAll: document.getElementById('btn-shortcuts-patch-all'),
    btnShortcutsRestoreAll: document.getElementById('btn-shortcuts-restore-all'),

    browsersListContainer: document.getElementById('browsers-list-container'),
    btnBrowsersRescan: document.getElementById('btn-browsers-rescan'),
    btnBrowsersUnpin: document.getElementById('btn-browsers-unpin'),

    winintModeLabel: document.getElementById('winint-mode-label'),
    winintTargetFile: document.getElementById('winint-target-file'),
    winintInstallStatus: document.getElementById('winint-install-status'),
    btnWinAutostart: document.getElementById('btn-win-autostart'),
    btnWinCtx: document.getElementById('btn-win-ctx'),
    btnWinStartMenu: document.getElementById('btn-win-startmenu'),
    rowWinInstallLocal: document.getElementById('row-win-install-local'),
    valWinInstallLocal: document.getElementById('val-win-install-local'),

    ytdlpStatusActive: document.getElementById('ytdlp-status-active'),
    ytdlpStatusEjs: document.getElementById('ytdlp-status-ejs'),
    ytdlpStatusLatest: document.getElementById('ytdlp-status-latest'),
    ytdlpStatusChecked: document.getElementById('ytdlp-status-checked'),
    ytdlpRestartNote: document.getElementById('ytdlp-restart-note'),
    ytdlpUpdateIndicator: document.getElementById('ytdlp-update-indicator'),
    valYtdlpUpdateAction: document.getElementById('val-ytdlp-update-action'),
    rowYtdlpRollback: document.getElementById('row-ytdlp-rollback'),
    valYtdlpBundled: document.getElementById('val-ytdlp-bundled'),

    appupdStatusCurrent: document.getElementById('appupd-status-current'),
    appupdStatusLatest: document.getElementById('appupd-status-latest'),
    appupdStatusChecked: document.getElementById('appupd-status-checked'),
    appupdDevNote: document.getElementById('appupd-dev-note'),
    appupdIndicator: document.getElementById('appupd-indicator'),
    valAppupdAction: document.getElementById('val-appupd-action'),

    tuiPromptOverlay: document.getElementById('tui-prompt-overlay'),
    tuiPromptTitle: document.getElementById('tui-prompt-title'),
    tuiPromptHint: document.getElementById('tui-prompt-hint'),
    tuiPromptInput: document.getElementById('tui-prompt-input'),
    btnTuiPromptOk: document.getElementById('btn-tui-prompt-ok'),
    btnTuiPromptReset: document.getElementById('btn-tui-prompt-reset'),
    btnTuiPromptCancel: document.getElementById('btn-tui-prompt-cancel'),

    tuiConfirmOverlay: document.getElementById('tui-confirm-overlay'),
    tuiConfirmTitle: document.getElementById('tui-confirm-title'),
    tuiConfirmMsg: document.getElementById('tui-confirm-msg'),
    btnTuiConfirmYes: document.getElementById('btn-tui-confirm-yes'),
    btnTuiConfirmNo: document.getElementById('btn-tui-confirm-no'),
  };

  // Explicit deterministic screen parent hierarchy
  const PARENT_SCREEN = {
    'screen-input': null,
    'screen-scraping': 'screen-input',
    'screen-format': 'screen-input',
    'screen-downloading': 'screen-input',
    'screen-complete': 'screen-input',
    'screen-error': 'screen-input',
    'screen-history': 'screen-input',
    'screen-settings-hub': 'screen-input',
    'screen-settings-postprocess': 'screen-settings-hub',
    'screen-settings-download': 'screen-settings-hub',
    'screen-settings-template': 'screen-settings-download',
    'screen-settings-proxy': 'screen-settings-hub',
    'screen-settings-custom-proxies': 'screen-settings-proxy',
    'screen-settings-proxy-filters': 'screen-settings-proxy',
    'screen-settings-proxy-profiles': 'screen-settings-proxy',
    'screen-settings-cookhook': 'screen-settings-hub',
    'screen-settings-browsers': 'screen-settings-cookhook',
    'screen-settings-shortcuts': 'screen-settings-cookhook',
    'screen-settings-winint': 'screen-settings-hub',
    'screen-settings-updates': 'screen-settings-hub',
  };

  function showToast(msg, kind = 'info', durationMs = 3200) {
    if (!el.toastBanner) return;
    el.toastBanner.textContent = msg;
    el.toastBanner.className = `toast-banner ${kind}`;
    if (appState.toastTimer) clearTimeout(appState.toastTimer);
    appState.toastTimer = setTimeout(() => {
      el.toastBanner.classList.add('hidden');
    }, durationMs);
  }

  function getActiveScreen() {
    return document.querySelector('.screen-view.active');
  }

  // Quick-jump back overrides: returning from quick-opened settings goes back to the actual caller screen
  const quickBackOverrides = Object.create(null);

  function getBackTargetId(screenId) {
    if (!screenId) return null;
    if (Object.prototype.hasOwnProperty.call(quickBackOverrides, screenId)) {
      return quickBackOverrides[screenId];
    }
    return PARENT_SCREEN[screenId] || null;
  }

  function clearQuickBackOverrides() {
    for (const key of Object.keys(quickBackOverrides)) {
      delete quickBackOverrides[key];
    }
  }

  function openQuickScreen(screenEl) {
    if (!screenEl) return;
    const prevActive = getActiveScreen();
    if (!prevActive || prevActive === screenEl) return;

    // Prevent back-navigation cycles if target is already in the current return chain
    const visited = [];
    let cur = prevActive.id;
    let foundAncestor = false;
    while (cur) {
      if (cur === screenEl.id) {
        foundAncestor = true;
        break;
      }
      if (visited.includes(cur)) break;
      visited.push(cur);
      cur = getBackTargetId(cur);
    }

    if (foundAncestor) {
      for (const id of visited) {
        delete quickBackOverrides[id];
      }
      showScreen(screenEl, { isBack: true });
      return;
    }

    quickBackOverrides[screenEl.id] = prevActive.id;
    showScreen(screenEl, { quickJump: true });
  }

  function showScreen(screenEl, opts = {}) {
    if (!screenEl) return;
    const silent = Boolean(opts && opts.silent);
    const isBack = Boolean(opts && opts.isBack);
    const quickJump = Boolean(opts && opts.quickJump);
    if (!isBack && !quickJump) {
      if (screenEl === el.screenInput) {
        clearQuickBackOverrides();
      } else if (screenEl.id) {
        delete quickBackOverrides[screenEl.id];
      }
    }
    const prevActive = getActiveScreen();
    if (prevActive === el.screenComplete && screenEl !== el.screenComplete) {
      cancelAutoCloseTimer();
    }
    if (prevActive === el.screenFormat && screenEl !== el.screenFormat) {
      hideTrimTooltip();
      cancelTrimInlineEdit();
    }
    if (appState.activeScreenAnim) {
      try { appState.activeScreenAnim.cancel(); } catch (_) {}
      appState.activeScreenAnim = null;
    }

    document.querySelectorAll('.screen-view').forEach((s) => s.classList.remove('active'));
    screenEl.classList.add('active');

    // Show persistent fixed top Back bar on all settings sub-screens and history
    if (el.subscreenNavBar) {
      const showTopBack = Boolean(
        screenEl.id && (screenEl.id.startsWith('screen-settings-') || screenEl.id === 'screen-history')
      );
      el.subscreenNavBar.classList.toggle('hidden', !showTopBack);
    }

    // Real-time non-blocking WAAPI fade-in (no fill:'forwards' -> never gets stuck dimmed!)
    if (!silent && prevActive !== screenEl && typeof screenEl.animate === 'function') {
      try {
        const anim = screenEl.animate(
          [
            { opacity: 0, transform: 'translateY(4px)' },
            { opacity: 1, transform: 'translateY(0px)' },
          ],
          {
            duration: 120,
            easing: 'cubic-bezier(0.16, 1, 0.3, 1)',
          }
        );
        appState.activeScreenAnim = anim;
        anim.onfinish = () => {
          if (appState.activeScreenAnim === anim) appState.activeScreenAnim = null;
        };
      } catch (_) {}
    }

    if (screenEl !== el.screenSettingsProxy && appState.pingInterval) {
      clearInterval(appState.pingInterval);
      appState.pingInterval = null;
    }

    if (screenEl === el.screenInput) {
      el.activeDlBanner.classList.toggle('hidden', !appState.isDownloading);
      if (!silent) setTimeout(() => el.urlInput.focus(), 40);
    } else if (screenEl === el.screenFormat) {
      if (!silent) setTimeout(() => el.formatChoiceInput.focus(), 40);
      requestAnimationFrame(() => positionTrimPills());
    } else if (screenEl === el.screenHistory) {
      loadHistoryList();
    } else if (screenEl === el.screenSettingsHub) {
      loadSettingsHubState();
    } else if (screenEl === el.screenSettingsPostprocess) {
      loadPostprocessState();
    } else if (screenEl === el.screenSettingsDownload) {
      loadDownloadSettingsState();
    } else if (screenEl === el.screenSettingsTemplate) {
      renderTemplateEditor();
      if (!silent && el.tmplEditorInput) setTimeout(() => el.tmplEditorInput.focus(), 40);
    } else if (screenEl === el.screenSettingsProxy) {
      loadProxyState();
      startPingPolling();
    } else if (screenEl === el.screenSettingsCustomProxies) {
      loadCustomProxiesEditor();
    } else if (screenEl === el.screenSettingsProxyFilters) {
      loadProxyFiltersState();
    } else if (screenEl === el.screenSettingsProxyProfiles) {
      loadProxyProfilesState();
    } else if (screenEl === el.screenSettingsCookhook) {
      loadCookhookState();
    } else if (screenEl === el.screenSettingsShortcuts) {
      loadShortcutsList();
    } else if (screenEl === el.screenSettingsBrowsers) {
      loadBrowsersList();
    } else if (screenEl === el.screenSettingsWinint) {
      loadWindowsIntegrationState();
    } else if (screenEl === el.screenSettingsUpdates) {
      loadAppUpdateState();
      loadYtdlpState();
    }

    // Trigger immediate height measurement on the exact transition frame
    scheduleWindowHeightSync(silent);
  }

  function goBack() {
    const active = getActiveScreen();
    if (!active) {
      showScreen(el.screenInput);
      return;
    }
    if (active === el.screenScraping) {
      cancelActiveScrape();
      return;
    }
    if (active === el.screenDownloading) {
      cancelActiveDownload();
      return;
    }
    let targetId = null;
    if (Object.prototype.hasOwnProperty.call(quickBackOverrides, active.id)) {
      targetId = quickBackOverrides[active.id];
      delete quickBackOverrides[active.id];
      if (targetId === 'screen-scraping' && !appState.spinnerTimer) {
        targetId = 'screen-input';
      } else if (targetId === 'screen-downloading' && !appState.isDownloading) {
        targetId = 'screen-input';
      }
    } else {
      targetId = PARENT_SCREEN[active.id];
    }
    if (targetId) {
      const targetEl = document.getElementById(targetId);
      if (targetEl) showScreen(targetEl, { isBack: true });
    }
  }

  document.querySelectorAll('.btn-go-back').forEach((btn) => {
    btn.addEventListener('click', goBack);
  });

  // --------------------------------------------------------------------------
  // Reactive Dynamic Window Height (measures real DOM content, zero hardcoding)
  // --------------------------------------------------------------------------
  const autoHeightState = {
    rafId: null,
    lastSentCssHeight: 0,
    initialized: false,
    lastClientWidth: window.innerWidth,
  };

  function _px(val) {
    const n = parseFloat(val);
    return Number.isFinite(n) ? n : 0;
  }

  function _measureElementNaturalHeight(node) {
    const cs = getComputedStyle(node);
    if (cs.display === 'none' || cs.visibility === 'hidden') return 0;

    const mt = _px(cs.marginTop);
    const mb = _px(cs.marginBottom);

    if (node.tagName === 'TEXTAREA') {
      const minH = Math.max(200, _px(cs.minHeight));
      const bt = _px(cs.borderTopWidth);
      const bb = _px(cs.borderBottomWidth);
      // Measure actual text lines without locking to flex-stretched height
      const lines = (node.value || '').split('\n').length;
      const lineH = _px(cs.lineHeight) || (_px(cs.fontSize) * 1.4) || 17;
      const pt = _px(cs.paddingTop);
      const pb = _px(cs.paddingBottom);
      const natural = Math.max(minH, Math.min(lines * lineH + pt + pb + bt + bb + 8, 360));
      return natural + mt + mb;
    }

    const flexGrow = parseFloat(cs.flexGrow) || 0;
    const isScrollableFlex =
      flexGrow > 0 && (cs.overflowY === 'auto' || cs.overflowY === 'scroll');

    if (isScrollableFlex) {
      const pt = _px(cs.paddingTop);
      const pb = _px(cs.paddingBottom);
      const bt = _px(cs.borderTopWidth);
      const bb = _px(cs.borderBottomWidth);
      const rowGap = _px(cs.rowGap);
      let childrenTotal = 0;
      let visibleCount = 0;

      for (const child of node.children) {
        const ccs = getComputedStyle(child);
        if (ccs.display === 'none') continue;
        const h = Math.max(child.scrollHeight || 0, child.getBoundingClientRect().height);
        childrenTotal += h + _px(ccs.marginTop) + _px(ccs.marginBottom);
        visibleCount += 1;
      }
      if (visibleCount > 1 && rowGap > 0) {
        childrenTotal += rowGap * (visibleCount - 1);
      }
      const minH = _px(cs.minHeight);
      return Math.max(minH, childrenTotal + pt + pb + bt + bb) + mt + mb;
    }

    const naturalH = Math.max(node.scrollHeight || 0, node.getBoundingClientRect().height);
    return naturalH + mt + mb;
  }

  function measureNaturalContentHeight() {
    const app = document.getElementById('app-container');
    const header = document.getElementById('terminal-header');
    const active = getActiveScreen();
    if (!app || !active) return 0;

    const appCs = getComputedStyle(app);
    let total = _px(appCs.paddingTop) + _px(appCs.paddingBottom);

    if (header) {
      const hcs = getComputedStyle(header);
      if (hcs.display !== 'none') {
        total += header.getBoundingClientRect().height + _px(hcs.marginTop) + _px(hcs.marginBottom);
      }
    }

    if (el.subscreenNavBar && !el.subscreenNavBar.classList.contains('hidden')) {
      const ncs = getComputedStyle(el.subscreenNavBar);
      if (ncs.display !== 'none') {
        total += el.subscreenNavBar.getBoundingClientRect().height + _px(ncs.marginTop) + _px(ncs.marginBottom);
      }
    }

    const activeCs = getComputedStyle(active);
    const activeGap = _px(activeCs.rowGap);
    let visibleChildren = 0;

    for (const child of active.children) {
      const h = _measureElementNaturalHeight(child);
      if (h > 0) {
        total += h;
        visibleChildren += 1;
      }
    }
    if (visibleChildren > 1 && activeGap > 0) {
      total += activeGap * (visibleChildren - 1);
    }

    // Account for visible modal overlays so they never get clipped on compact screens
    const overlays = [el.tuiPromptOverlay, el.tuiConfirmOverlay];
    for (const ov of overlays) {
      if (ov && !ov.classList.contains('hidden')) {
        const box = ov.querySelector('.tui-modal-box');
        if (box) {
          const modalNeeded = box.getBoundingClientRect().height + 48;
          if (modalNeeded > total) total = modalNeeded;
        }
      }
    }

    return Math.ceil(total + 8);
  }

  function scheduleWindowHeightSync(immediate = false) {
    if (autoHeightState.rafId !== null && !immediate) return;
    if (autoHeightState.rafId !== null) {
      cancelAnimationFrame(autoHeightState.rafId);
      autoHeightState.rafId = null;
    }
    autoHeightState.rafId = requestAnimationFrame(() => {
      autoHeightState.rafId = null;
      if (!window.pywebview || !window.pywebview.api || !window.pywebview.api.set_content_height) return;
      const targetH = measureNaturalContentHeight();
      if (targetH <= 0) return;

      const isFirst = !autoHeightState.initialized;
      if (!isFirst && !immediate && Math.abs(targetH - autoHeightState.lastSentCssHeight) < 2) {
        return;
      }
      autoHeightState.lastSentCssHeight = targetH;
      autoHeightState.initialized = true;
      window.pywebview.api.set_content_height(
        targetH,
        window.devicePixelRatio || 1.0,
        Boolean(immediate || isFirst)
      );
    });
  }

  function initAutoHeightObservers() {
    const app = document.getElementById('app-container');
    if (app && typeof MutationObserver !== 'undefined') {
      const mo = new MutationObserver(() => scheduleWindowHeightSync(false));
      mo.observe(app, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['class', 'style'],
        characterData: true,
      });
    }
    // Also observe modal overlays (they live outside #app-container or as fixed siblings)
    for (const ov of [el.tuiPromptOverlay, el.tuiConfirmOverlay]) {
      if (ov && typeof MutationObserver !== 'undefined') {
        const mo = new MutationObserver(() => scheduleWindowHeightSync(false));
        mo.observe(ov, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['class', 'style'],
        });
      }
    }
    // Re-measure when horizontal width changes (text wrapping changes natural height)
    window.addEventListener('resize', () => {
      if (Math.abs(window.innerWidth - autoHeightState.lastClientWidth) >= 2) {
        autoHeightState.lastClientWidth = window.innerWidth;
        scheduleWindowHeightSync(false);
        if (getActiveScreen() === el.screenFormat) {
          positionTrimPills();
        }
      }
    });
    // Live-adapt custom proxies textarea when user types/pastes lines
    if (el.customProxiesTextarea) {
      el.customProxiesTextarea.addEventListener('input', () => scheduleWindowHeightSync(false));
    }
  }

  // --------------------------------------------------------------------------
  // Initialization & External Commands (Tray / Explorer / Second Launch)
  // --------------------------------------------------------------------------
  window.addEventListener('pywebviewready', async () => {
    initAutoHeightObservers();
    await loadInitialState();
    scheduleWindowHeightSync(true);
  });

  async function loadInitialState() {
    try {
      const state = await window.pywebview.api.get_initial_state();
      applyStatusState(state);

      if (state.initial_url) {
        el.urlInput.value = state.initial_url;
      }
      const launch = state.launch || {};
      if (launch.open_settings) {
        showScreen(el.screenSettingsHub);
      } else if (state.initial_url && (launch.auto_download || launch.mode)) {
        submitUrl(true, launch.mode || null);
      }
    } catch (e) {
      showToast('Ошибка инициализации UI', 'err');
    }
  }

  function applyStatusState(state) {
    if (!state) return;
    if (state.proxy) appState.proxy = state.proxy;
    if (state.cookies) appState.cookies = state.cookies;
    if (state.current_dir) appState.current_dir = state.current_dir;
    if (Array.isArray(state.quick_folders)) appState.quick_folders = state.quick_folders;
    if (state.config) appState.config = state.config;
    renderHeaderStatus();
    renderQuickFolders();
  }

  function renderHeaderStatus() {
    const px = appState.proxy || {};
    const pxHasAny = px.has_any_nodes !== undefined ? px.has_any_nodes : px.has_nodes;
    if (px.is_syncing && px.sync_mode === 'manual' && !px.is_running) {
      el.badgeProxy.textContent = 'Proxy (SYNC...)';
      el.badgeProxy.className = 'badge yellow clickable';
    } else if (!px.enabled) {
      el.badgeProxy.textContent = 'Proxy (OFF)';
      el.badgeProxy.className = 'badge white clickable';
    } else if (pxHasAny === false || (!px.is_running && px.country === 'NO NODES')) {
      el.badgeProxy.textContent = 'Proxy (NO NODES)';
      el.badgeProxy.className = 'badge yellow clickable';
    } else if (px.is_running) {
      const shPart = px.shared_port_active ? ` :${px.shared_port || 10808}` : '';
      const syncPart = (px.is_syncing && px.sync_mode === 'manual') ? ' SYNC' : '';
      const dispCountry = (px.country && px.country !== 'NO NODES') ? px.country : (px.shared_country || 'ON');
      el.badgeProxy.textContent = `Proxy (${dispCountry}${shPart}${syncPart})`;
      el.badgeProxy.className = 'badge green clickable';
    } else {
      el.badgeProxy.textContent = 'Proxy (OFF)';
      el.badgeProxy.className = 'badge white clickable';
    }

    const ck = appState.cookies || {};
    setCookieBadge(el.badgeYt, 'YT', ck.yt);
    el.currentDir.textContent = appState.current_dir || '';
  }

  function setCookieBadge(badgeEl, label, status) {
    const st = (status || 'none').toLowerCase();
    badgeEl.textContent = label;
    if (st === 'fresh') badgeEl.className = 'badge green clickable';
    else if (st === 'expiring') badgeEl.className = 'badge yellow clickable';
    else if (st === 'expired') badgeEl.className = 'badge red clickable';
    else badgeEl.className = 'badge white clickable';
  }

  window.onStatusUpdate = function (state) {
    applyStatusState(state);
  };

  window.onExternalCommand = function (cmd) {
    if (!cmd) return;
    cancelAutoCloseTimer();
    if (cmd.dir) {
      appState.current_dir = cmd.dir;
      renderHeaderStatus();
      showToast(`Папка: ${cmd.dir}`, 'info');
    }
    if (cmd.open_settings) {
      showScreen(el.screenSettingsHub);
      return;
    }
    if (cmd.url) {
      el.urlInput.value = cmd.url;
      if (cmd.auto_download || cmd.mode) {
        submitUrl(true, cmd.mode || null);
      } else {
        showScreen(el.screenInput);
      }
    } else if (!getActiveScreen() || getActiveScreen() === el.screenInput) {
      showScreen(el.screenInput);
    }
  };

  window.onWindowHidden = function () {
    cancelAutoCloseTimer();
    closeTuiPrompt();
    closeConfirmModal();
    closeQuickFolderInput();
    hideTrimTooltip();
    cancelTrimInlineEdit();
    if (appState.isDownloading) return;
    const active = getActiveScreen();
    if (active === el.screenScraping) return;
    el.urlInput.value = '';
    if (active !== el.screenInput) {
      showScreen(el.screenInput, { silent: true });
    } else {
      scheduleWindowHeightSync(true);
    }
  };

  // Header & Footer Navigation
  el.badgeProxy.addEventListener('click', () => openQuickScreen(el.screenSettingsProxy));
  el.badgeYt.addEventListener('click', () => openQuickScreen(el.screenSettingsCookhook));
  el.hintSettings.addEventListener('click', () => showScreen(el.screenSettingsHub));
  el.hintCookhook.addEventListener('click', () => openQuickScreen(el.screenSettingsCookhook));
  el.hintProxy.addEventListener('click', () => openQuickScreen(el.screenSettingsProxy));
  el.hintDir.addEventListener('click', chooseDirectory);
  if (el.hintHistory) el.hintHistory.addEventListener('click', () => showScreen(el.screenHistory));
  el.currentDir.addEventListener('click', chooseDirectory);
  el.btnChangeDir.addEventListener('click', chooseDirectory);
  el.btnReturnDl.addEventListener('click', () => showScreen(el.screenDownloading));

  async function chooseDirectory() {
    try {
      const res = await window.pywebview.api.browse_folder();
      if (res && res.success && res.path) {
        appState.current_dir = res.path;
        el.currentDir.textContent = res.path;
        if (Array.isArray(res.quick_folders)) {
          appState.quick_folders = res.quick_folders;
        }
        renderQuickFolders();
        showToast('Папка обновлена', 'ok');
      }
    } catch (e) {
      showToast('Не удалось выбрать папку', 'err');
    }
  }

  // --------------------------------------------------------------------------
  // Quick Folders Bar in Header
  // --------------------------------------------------------------------------
  function formatQuickFolderLabel(rawPath) {
    const cleaned = String(rawPath || '').trim().replace(/[\\/]+$/, '');
    if (!cleaned) return '';
    const parts = cleaned.split(/[\\/]/).filter(Boolean);
    const leaf = parts.length ? parts[parts.length - 1] : cleaned;
    if (leaf.length > 14) {
      return `${leaf.slice(0, 6)}...${leaf.slice(-6)}`;
    }
    return leaf;
  }

  function renderQuickFolders() {
    if (!el.quickFoldersList) return;
    const folders = Array.isArray(appState.quick_folders) ? appState.quick_folders : [];
    const curNorm = (appState.current_dir || '').replace(/[\\/]+$/, '').toLowerCase();
    el.quickFoldersList.innerHTML = '';

    folders.forEach((item) => {
      if (!item || !item.path) return;
      const itemNorm = String(item.path).replace(/[\\/]+$/, '').toLowerCase();
      const isActive = item.active !== undefined ? Boolean(item.active) : (Boolean(curNorm) && itemNorm === curNorm);
      const label = item.label || formatQuickFolderLabel(item.path);

      const pill = document.createElement('div');
      pill.className = 'qf-pill' + (isActive ? ' active' : '') + (item.exists === false ? ' missing' : '');
      pill.setAttribute('role', 'button');
      pill.setAttribute('tabindex', '0');
      pill.setAttribute('data-path', item.path);
      pill.title = item.exists === false ? `${item.path} (папка отсутствует на диске)` : item.path;

      const textSpan = document.createElement('span');
      textSpan.className = 'qf-label';
      textSpan.textContent = label;
      pill.appendChild(textSpan);

      const rmBtn = document.createElement('button');
      rmBtn.type = 'button';
      rmBtn.className = 'qf-remove';
      rmBtn.textContent = '—';
      rmBtn.title = 'Убрать из быстрых папок';
      rmBtn.setAttribute('aria-label', `Удалить ${label} из быстрых папок`);
      rmBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        await handleRemoveQuickFolder(item.path, label);
      });
      pill.appendChild(rmBtn);

      pill.addEventListener('click', () => handleSelectQuickFolder(item.path, label));
      pill.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handleSelectQuickFolder(item.path, label);
        }
      });

      el.quickFoldersList.appendChild(pill);
    });
  }

  async function handleSelectQuickFolder(folderPath, label) {
    try {
      const res = await window.pywebview.api.select_quick_folder(folderPath);
      if (res && Array.isArray(res.quick_folders)) {
        appState.quick_folders = res.quick_folders;
      }
      if (res && res.success && res.path) {
        appState.current_dir = res.path;
        el.currentDir.textContent = res.path;
        renderQuickFolders();
        showToast(`Папка: ${label || formatQuickFolderLabel(res.path)}`, 'ok', 2200);
        return;
      }
      renderQuickFolders();
      if (res && res.missing) {
        const target = res.resolved_path || folderPath;
        showConfirmModal(
          `Папка «${target}» не найдена на диске. Создать её заново?`,
          async () => {
            await submitAddQuickFolderPath(target, true);
          },
          null,
          {
            title: 'ПАПКА НЕ НАЙДЕНА',
            yesLabel: '[ Создать папку ]',
            noLabel: '[ Отмена (Esc) ]',
          }
        );
        return;
      }
      showToast((res && res.error) || 'Не удалось выбрать папку', 'err');
    } catch (e) {
      showToast('Ошибка переключения папки', 'err');
    }
  }

  async function handleRemoveQuickFolder(folderPath, label) {
    try {
      const res = await window.pywebview.api.remove_quick_folder(folderPath);
      if (res && Array.isArray(res.quick_folders)) {
        appState.quick_folders = res.quick_folders;
      }
      renderQuickFolders();
      if (res && res.removed) {
        showToast(`Убрано: ${label}`, 'info', 2000);
      }
    } catch (e) {
      showToast('Не удалось убрать папку', 'err');
    }
  }

  function openQuickFolderInput() {
    if (!el.quickFolderAddWrap || !el.quickFolderInput || !el.btnQuickFolderAdd) return;
    appState.quickFolderInputOpen = true;
    el.quickFolderAddWrap.classList.remove('hidden');
    el.btnQuickFolderAdd.classList.add('open');
    el.btnQuickFolderAdd.title = 'Закрыть поле ввода (Esc)';
    el.quickFolderInput.classList.remove('error');
    el.quickFolderInput.value = '';
    setTimeout(() => {
      if (appState.quickFolderInputOpen && el.quickFolderInput) el.quickFolderInput.focus();
    }, 20);
  }

  function closeQuickFolderInput() {
    if (!el.quickFolderAddWrap || !el.quickFolderInput || !el.btnQuickFolderAdd) return;
    appState.quickFolderInputOpen = false;
    el.quickFolderAddWrap.classList.add('hidden');
    el.btnQuickFolderAdd.classList.remove('open');
    el.btnQuickFolderAdd.title = 'Добавить быструю папку';
    el.quickFolderInput.classList.remove('error');
    el.quickFolderInput.value = '';
  }

  async function submitAddQuickFolderPath(rawPath, createIfMissing) {
    const cleaned = String(rawPath || '').trim();
    if (!cleaned) {
      closeQuickFolderInput();
      return;
    }
    try {
      const res = await window.pywebview.api.add_quick_folder(cleaned, Boolean(createIfMissing));
      if (res && Array.isArray(res.quick_folders)) {
        appState.quick_folders = res.quick_folders;
      }
      if (res && res.success) {
        if (res.path) {
          appState.current_dir = res.path;
          el.currentDir.textContent = res.path;
        }
        closeQuickFolderInput();
        renderQuickFolders();
        if (el.quickFoldersList) {
          el.quickFoldersList.scrollLeft = el.quickFoldersList.scrollWidth;
        }
        const msg = res.created
          ? `Создана и добавлена: ${res.label}`
          : (res.already_present ? `Папка уже в списке: ${res.label}` : `Добавлена: ${res.label}`);
        showToast(msg, 'ok', 2600);
        return;
      }
      if (res && res.needs_create) {
        const target = res.resolved_path || cleaned;
        showConfirmModal(
          `Папка «${target}» не существует. Создать её и добавить в быстрые?`,
          async () => {
            await submitAddQuickFolderPath(target, true);
          },
          () => {
            if (appState.quickFolderInputOpen && el.quickFolderInput) {
              setTimeout(() => el.quickFolderInput.focus(), 20);
            }
          },
          {
            title: 'СОЗДАНИЕ ПАПКИ',
            yesLabel: '[ Создать и добавить ]',
            noLabel: '[ Отмена (Esc) ]',
          }
        );
        return;
      }
      if (el.quickFolderInput) {
        el.quickFolderInput.classList.add('error');
        el.quickFolderInput.focus();
      }
      showToast((res && res.error) || 'Некорректный путь к папке', 'err', 3600);
    } catch (e) {
      showToast('Не удалось добавить папку', 'err');
    }
  }

  if (el.btnQuickFolderBrowse) {
    el.btnQuickFolderBrowse.addEventListener('click', async (e) => {
      e.preventDefault();
      e.stopPropagation();
      try {
        const picker = (window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder_path)
          ? window.pywebview.api.pick_folder_path
          : null;
        if (!picker) return;
        const res = await picker();
        if (res && res.success && res.path) {
          if (el.quickFolderInput) {
            el.quickFolderInput.value = res.path;
            el.quickFolderInput.classList.remove('error');
          }
          await submitAddQuickFolderPath(res.path, false);
        } else if (appState.quickFolderInputOpen && el.quickFolderInput) {
          el.quickFolderInput.focus();
        }
      } catch (_) {
        showToast('Не удалось открыть выбор папки', 'err');
      }
    });
  }
  if (el.btnQuickFolderAdd) {
    el.btnQuickFolderAdd.addEventListener('click', () => {
      if (appState.quickFolderInputOpen) {
        closeQuickFolderInput();
      } else {
        openQuickFolderInput();
      }
    });
  }
  if (el.quickFolderInput) {
    el.quickFolderInput.addEventListener('input', () => {
      el.quickFolderInput.classList.remove('error');
    });
    el.quickFolderInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        e.stopPropagation();
        submitAddQuickFolderPath(el.quickFolderInput.value, false);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        closeQuickFolderInput();
      }
    });
  }
  if (el.quickFoldersList) {
    el.quickFoldersList.addEventListener('wheel', (e) => {
      if (el.quickFoldersList.scrollWidth > el.quickFoldersList.clientWidth && Math.abs(e.deltaY) > 0) {
        e.preventDefault();
        el.quickFoldersList.scrollLeft += e.deltaY;
      }
    }, { passive: false });
  }

  // --------------------------------------------------------------------------
  // Screen 1: URL Input & Scraping with Honest Cancellation
  // --------------------------------------------------------------------------
  el.btnPaste.addEventListener('click', async () => {
    try {
      const res = await window.pywebview.api.read_clipboard();
      if (res && res.success && res.text && res.text.trim()) {
        el.urlInput.value = res.text.trim();
      }
    } catch (e) { /* ignore */ }
    el.urlInput.focus();
  });

  el.btnSubmit.addEventListener('click', () => submitUrl(false, null));

  el.urlInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      submitUrl(e.shiftKey, null);
    } else if (!el.urlInput.value.trim()) {
      if (e.key === '1') { e.preventDefault(); showScreen(el.screenSettingsHub); }
      else if (e.key === '2') { e.preventDefault(); openQuickScreen(el.screenSettingsCookhook); }
      else if (e.key === '3') { e.preventDefault(); openQuickScreen(el.screenSettingsProxy); }
      else if (e.key === '4') { e.preventDefault(); chooseDirectory(); }
      else if (e.key === '5') { e.preventDefault(); showScreen(el.screenHistory); }
    }
  });

  async function submitUrl(autoDownload, forcedMode) {
    const rawVal = el.urlInput.value.trim();
    if (!rawVal) return;

    if (rawVal === '1') { el.urlInput.value = ''; showScreen(el.screenSettingsHub); return; }
    if (rawVal === '2') { el.urlInput.value = ''; openQuickScreen(el.screenSettingsCookhook); return; }
    if (rawVal === '3') { el.urlInput.value = ''; openQuickScreen(el.screenSettingsProxy); return; }
    if (rawVal === '4') { el.urlInput.value = ''; chooseDirectory(); return; }
    if (rawVal === '5') { el.urlInput.value = ''; showScreen(el.screenHistory); return; }
    if (['q', 'exit', 'quit'].includes(rawVal.toLowerCase())) {
      window.pywebview.api.window_hide();
      return;
    }

    const mySeq = ++appState.activeScrapeSeq;
    resetTrimState();
    showScreen(el.screenScraping);
    startSpinner();

    try {
      const res = await window.pywebview.api.scrape_url(rawVal);
      if (mySeq !== appState.activeScrapeSeq) return; // Cancelled or superseded
      stopSpinner();

      if (res.cancelled) return;
      if (!res.success) {
        showError(res.error || 'Ошибка скрапинга');
        return;
      }

      const summary = res.summary;
      if (autoDownload) {
        let chosen = null;
        if (forcedMode === 'audio') {
          chosen = summary.recommended_audio_option || (summary.audio_menu_options && summary.audio_menu_options[0]);
        } else if (forcedMode === 'video') {
          chosen = (summary.video_options && summary.video_options.find((v) => v.is_recommended))
            || (summary.video_options && summary.video_options[0])
            || summary.recommended_option;
        } else {
          chosen = summary.recommended_option || (summary.video_options && summary.video_options[0]) || (summary.audio_menu_options && summary.audio_menu_options[0]);
        }
        if (chosen) {
          requestStartDownload(chosen.id, chosen.label, chosen);
          return;
        }
      }

      renderFormatSelection(summary);
      showScreen(el.screenFormat);
    } catch (e) {
      if (mySeq !== appState.activeScrapeSeq) return;
      stopSpinner();
      showError(String(e));
    }
  }

  function startSpinner() {
    stopSpinner();
    const sp = document.getElementById('ascii-spinner');
    appState.spinnerIdx = 0;
    appState.spinnerTimer = setInterval(() => {
      appState.spinnerIdx = (appState.spinnerIdx + 1) % appState.spinnerFrames.length;
      if (sp) sp.textContent = appState.spinnerFrames[appState.spinnerIdx];
    }, 110);
  }

  function stopSpinner() {
    if (appState.spinnerTimer) {
      clearInterval(appState.spinnerTimer);
      appState.spinnerTimer = null;
    }
  }

  async function cancelActiveScrape() {
    appState.activeScrapeSeq++;
    stopSpinner();
    showScreen(el.screenInput);
    try {
      await window.pywebview.api.cancel_scrape();
    } catch (e) { /* ignore */ }
  }

  el.btnCancelScrape.addEventListener('click', cancelActiveScrape);

  // --------------------------------------------------------------------------
  // Interactive Timeline Trimmer + Chapters + SponsorBlock
  // --------------------------------------------------------------------------
  const trimState = {
    mediaId: '',
    duration: 0,
    start: 0,
    end: 0,
    chapters: [],
    sbSegments: [],
    sbCutIds: new Set(),
    sbReqSeq: 0,
    dragging: null,
    editing: null,
    snapTimer: null,
  };

  function resetTrimState() {
    trimState.mediaId = '';
    trimState.duration = 0;
    trimState.start = 0;
    trimState.end = 0;
    trimState.chapters = [];
    trimState.sbSegments = [];
    trimState.sbCutIds = new Set();
    trimState.sbReqSeq += 1;
    trimState.dragging = null;
    cancelTrimInlineEdit();
    hideTrimTooltip();
    if (el.mediaTrimmer) el.mediaTrimmer.classList.add('hidden');
  }

  function formatTrimTime(rawSec, forceHours = false) {
    const s = Math.max(0, Math.round(Number(rawSec) || 0));
    const hrs = Math.floor(s / 3600);
    const mins = Math.floor((s % 3600) / 60);
    const secs = s % 60;
    if (hrs > 0 || forceHours) {
      return `${hrs}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
    }
    return `${mins}:${String(secs).padStart(2, '0')}`;
  }

  function parseTrimTimeInput(raw, maxDuration) {
    const s = String(raw || '').trim().replace(/,/g, '.');
    if (!s) return null;
    let total = NaN;
    if (s.includes(':')) {
      const parts = s.split(':').map((p) => p.trim());
      if (parts.length < 2 || parts.length > 3) return null;
      const nums = parts.map((p) => Number(p));
      if (nums.some((n) => !Number.isFinite(n) || n < 0)) return null;
      if (parts.length === 2) {
        const [m, sec] = nums;
        if (!Number.isInteger(m) || sec >= 60) return null;
        total = m * 60 + sec;
      } else {
        const [h, m, sec] = nums;
        if (!Number.isInteger(h) || !Number.isInteger(m) || m >= 60 || sec >= 60) return null;
        total = h * 3600 + m * 60 + sec;
      }
    } else {
      if (!/^\d+(\.\d+)?$/.test(s)) return null;
      total = Number(s);
    }
    if (!Number.isFinite(total) || total < 0) return null;
    return Math.max(0, Math.min(maxDuration, total));
  }

  function formatBytesRu(bytes) {
    const b = Number(bytes) || 0;
    if (b <= 0) return '';
    if (b < 1024 * 1024) return `${Math.max(1, Math.round(b / 1024))} КБ`;
    if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} МБ`;
    return `${(b / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
  }

  function showTrimTooltip(clientX, anchorTopY, opts) {
    if (!el.trimTooltip) return;
    el.trimTooltip.innerHTML = '';

    const topRow = document.createElement('div');
    topRow.className = 'trim-tooltip-top';
    if (opts.color) {
      const dot = document.createElement('span');
      dot.className = 'trim-tooltip-dot';
      dot.style.background = opts.color;
      topRow.appendChild(dot);
    }
    const titleEl = document.createElement('span');
    titleEl.className = 'trim-tooltip-title';
    titleEl.textContent = opts.title || '';
    topRow.appendChild(titleEl);
    el.trimTooltip.appendChild(topRow);

    if (opts.time || opts.hint) {
      const bottomRow = document.createElement('div');
      bottomRow.className = 'trim-tooltip-bottom';
      if (opts.time) {
        const timeEl = document.createElement('span');
        timeEl.className = 'trim-tooltip-time';
        timeEl.textContent = opts.time;
        bottomRow.appendChild(timeEl);
      }
      if (opts.hint) {
        const hintEl = document.createElement('span');
        hintEl.className = 'trim-tooltip-hint';
        hintEl.textContent = opts.hint;
        bottomRow.appendChild(hintEl);
      }
      el.trimTooltip.appendChild(bottomRow);
    }

    el.trimTooltip.classList.remove('hidden');
    const rect = el.trimTooltip.getBoundingClientRect();
    const halfW = (rect.width || 110) / 2;
    const pad = 10;
    const clampedX = Math.max(pad + halfW, Math.min(window.innerWidth - pad - halfW, clientX));
    const stageTop = el.trimStage ? el.trimStage.getBoundingClientRect().top : anchorTopY;
    const topY = Math.max(30, stageTop - 4);
    el.trimTooltip.style.left = `${clampedX}px`;
    el.trimTooltip.style.top = `${topY}px`;
  }

  function hideTrimTooltip() {
    if (el.trimTooltip) el.trimTooltip.classList.add('hidden');
  }

  function getSnapTargets() {
    const targets = [0, trimState.duration];
    for (const ch of trimState.chapters) {
      if (Number.isFinite(ch.start_time)) targets.push(ch.start_time);
      if (Number.isFinite(ch.end_time)) targets.push(ch.end_time);
    }
    for (const seg of trimState.sbSegments) {
      if (Number.isFinite(seg.start)) targets.push(seg.start);
      if (Number.isFinite(seg.end)) targets.push(seg.end);
    }
    return targets;
  }

  function snapTrimTime(rawSec, skipSnap) {
    if (skipSnap || trimState.duration <= 0) {
      return { value: rawSec, snapped: false, snapSec: null };
    }
    const threshold = Math.max(0.45, trimState.duration * 0.014);
    let best = null;
    let bestDist = threshold + 1;
    for (const t of getSnapTargets()) {
      const d = Math.abs(t - rawSec);
      if (d <= threshold && d < bestDist) {
        best = t;
        bestDist = d;
      }
    }
    if (best !== null) {
      return { value: best, snapped: true, snapSec: best };
    }
    return { value: rawSec, snapped: false, snapSec: null };
  }

  function flashSnapGuide(snapSec, handleEl) {
    if (!el.trimSnapGuide || trimState.duration <= 0) return;
    if (snapSec === null || snapSec === undefined) {
      el.trimSnapGuide.classList.add('hidden');
      if (handleEl) handleEl.classList.remove('snapped');
      return;
    }
    const pct = Math.max(0, Math.min(100, (snapSec / trimState.duration) * 100));
    el.trimSnapGuide.style.left = `${pct}%`;
    el.trimSnapGuide.classList.remove('hidden');
    if (handleEl) handleEl.classList.add('snapped');
  }

  function initTrimmerForSummary(summary) {
    resetTrimState();
    const dur = Number(summary && summary.duration_seconds) || 0;
    if (!el.mediaTrimmer || dur <= 0 || (summary && summary.is_playlist)) {
      return;
    }
    trimState.mediaId = String((summary && summary.media_id) || '');
    trimState.duration = dur;
    trimState.start = 0;
    trimState.end = dur;
    trimState.chapters = Array.isArray(summary && summary.chapters) ? summary.chapters : [];

    el.mediaTrimmer.classList.remove('hidden');
    renderTrimChapters();
    renderTrimSponsorBlock();
    updateTrimmerVisuals();
    requestAnimationFrame(() => positionTrimPills());

    if (trimState.mediaId && window.pywebview && window.pywebview.api && window.pywebview.api.fetch_sponsorblock) {
      fetchSponsorBlockForCurrent(trimState.mediaId);
    }
  }

  async function fetchSponsorBlockForCurrent(videoId) {
    const mySeq = ++trimState.sbReqSeq;
    try {
      const res = await window.pywebview.api.fetch_sponsorblock(videoId);
      if (mySeq !== trimState.sbReqSeq || trimState.mediaId !== videoId) return;
      if (res && res.success && Array.isArray(res.segments)) {
        trimState.sbSegments = res.segments.map((s, idx) => ({
          id: String(s.uuid || s.id || `sb_${idx}`),
          category: String(s.category || ''),
          label: String(s.label || s.category_label || s.category || ''),
          color: String(s.color || '#00d400'),
          start: Number(s.start_time !== undefined ? s.start_time : s.start) || 0,
          end: Number(s.end_time !== undefined ? s.end_time : s.end) || 0,
          is_poi: Boolean(s.is_poi),
          cuttable: Boolean(s.is_cuttable !== undefined ? s.is_cuttable : s.cuttable),
        }));
        renderTrimSponsorBlock();
        updateTrimmerVisuals();
        scheduleWindowHeightSync(false);
      }
    } catch (_) {
      /* ignore silent SB fetch failure */
    }
  }

  function renderTrimChapters() {
    if (!el.trimChaptersLayer) return;
    el.trimChaptersLayer.innerHTML = '';
    const dur = trimState.duration;
    if (dur <= 0) return;

    const chapters = trimState.chapters.length > 0
      ? trimState.chapters
      : [{ title: 'Всё видео', start_time: 0, end_time: dur, _synthetic: true }];

    chapters.forEach((ch, idx) => {
      const s = Math.max(0, Math.min(dur, Number(ch.start_time) || 0));
      const e = Math.max(s, Math.min(dur, Number(ch.end_time) || dur));
      if (e - s <= 0.05) return;

      const leftPct = (s / dur) * 100;
      const widthPct = ((e - s) / dur) * 100;
      const seg = document.createElement('div');
      seg.className = 'trim-chapter-seg';
      seg.style.left = `${leftPct}%`;
      seg.style.width = chapters.length > 1 && idx < chapters.length - 1
        ? `calc(${widthPct}% - 2px)`
        : `${widthPct}%`;

      if (!ch._synthetic) {
        const rangeText = `${formatTrimTime(s)} – ${formatTrimTime(e)}`;
        seg.addEventListener('mouseenter', (ev) => {
          const r = el.trimTrackRail.getBoundingClientRect();
          showTrimTooltip(ev.clientX, r.top, {
            title: ch.title || `Часть ${idx + 1}`,
            time: rangeText,
            hint: '2× клик',
          });
        });
        seg.addEventListener('mousemove', (ev) => {
          const r = el.trimTrackRail.getBoundingClientRect();
          showTrimTooltip(ev.clientX, r.top, {
            title: ch.title || `Часть ${idx + 1}`,
            time: rangeText,
            hint: '2× клик',
          });
        });
        seg.addEventListener('mouseleave', hideTrimTooltip);
      }

      el.trimChaptersLayer.appendChild(seg);
    });
  }

  function renderTrimSponsorBlock() {
    if (!el.trimSbLayer) return;
    el.trimSbLayer.innerHTML = '';
    const dur = trimState.duration;
    if (dur <= 0 || !trimState.sbSegments.length) return;

    trimState.sbSegments.forEach((seg) => {
      if (seg.is_poi) {
        const pct = Math.max(0, Math.min(100, (seg.start / dur) * 100));
        const pin = document.createElement('div');
        pin.className = 'trim-sb-poi';
        pin.style.left = `${pct}%`;
        if (seg.color) pin.style.background = seg.color;
        const tStr = formatTrimTime(seg.start);
        pin.addEventListener('mouseenter', (ev) => {
          const r = el.trimTrackRail.getBoundingClientRect();
          showTrimTooltip(ev.clientX, r.top, {
            color: seg.color || '#b5456f',
            title: seg.label || 'Главный момент',
            time: tStr,
            hint: 'клик — старт',
          });
        });
        pin.addEventListener('mousemove', (ev) => {
          const r = el.trimTrackRail.getBoundingClientRect();
          showTrimTooltip(ev.clientX, r.top, {
            color: seg.color || '#b5456f',
            title: seg.label || 'Главный момент',
            time: tStr,
            hint: 'клик — старт',
          });
        });
        pin.addEventListener('mouseleave', hideTrimTooltip);
        pin.addEventListener('click', (ev) => {
          ev.stopPropagation();
          const minGap = Math.min(1, dur);
          trimState.start = Math.max(0, Math.min(trimState.end - minGap, seg.start));
          updateTrimmerVisuals();
          updateFormatDynamicSizes();
          showToast(`Начало с главного момента (${tStr})`, 'info', 2000);
        });
        el.trimSbLayer.appendChild(pin);
        return;
      }

      const s = Math.max(0, Math.min(dur, Number(seg.start) || 0));
      const e = Math.max(s, Math.min(dur, Number(seg.end) || 0));
      if (e - s <= 0.1) return;

      const leftPct = (s / dur) * 100;
      const widthPct = Math.max(0.45, ((e - s) / dur) * 100);
      const bar = document.createElement('div');
      const isCut = trimState.sbCutIds.has(seg.id);
      bar.className = 'trim-sb-seg' + (isCut ? ' is-cut' : '');
      bar.style.left = `${leftPct}%`;
      bar.style.width = `${widthPct}%`;
      bar.style.backgroundColor = seg.color || '#2f8f3f';

      const rangeText = `${formatTrimTime(s)} – ${formatTrimTime(e)}`;
      const buildTooltipOpts = () => {
        const activeCut = trimState.sbCutIds.has(seg.id);
        let hint = '';
        if (seg.cuttable) {
          hint = activeCut ? 'вырезано · клик' : 'клик — вырез';
        }
        return {
          color: seg.color || '#2f8f3f',
          title: seg.label || seg.category,
          time: rangeText,
          hint,
        };
      };

      bar.addEventListener('mouseenter', (ev) => {
        const r = el.trimTrackRail.getBoundingClientRect();
        showTrimTooltip(ev.clientX, r.top, buildTooltipOpts());
      });
      bar.addEventListener('mousemove', (ev) => {
        const r = el.trimTrackRail.getBoundingClientRect();
        showTrimTooltip(ev.clientX, r.top, buildTooltipOpts());
      });
      bar.addEventListener('mouseleave', hideTrimTooltip);

      if (seg.cuttable) {
        bar.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (trimState.sbCutIds.has(seg.id)) {
            trimState.sbCutIds.delete(seg.id);
          } else {
            trimState.sbCutIds.add(seg.id);
          }
          bar.classList.toggle('is-cut', trimState.sbCutIds.has(seg.id));
          updateTrimmerVisuals();
          updateFormatDynamicSizes();
          const r = el.trimTrackRail.getBoundingClientRect();
          showTrimTooltip(ev.clientX, r.top, buildTooltipOpts());
        });
      }

      el.trimSbLayer.appendChild(bar);
    });
  }

  function getActiveCutSegmentsInBounds() {
    if (!trimState.sbCutIds.size || trimState.duration <= 0) return [];
    const out = [];
    for (const seg of trimState.sbSegments) {
      if (!seg.cuttable || !trimState.sbCutIds.has(seg.id)) continue;
      const cs = Math.max(trimState.start, seg.start);
      const ce = Math.min(trimState.end, seg.end);
      if (ce - cs > 0.25) {
        out.push([Number(cs.toFixed(3)), Number(ce.toFixed(3))]);
      }
    }
    return out;
  }

  function computeClientKeptDuration() {
    const dur = trimState.duration;
    if (dur <= 0) return 0;
    const s = Math.max(0, Math.min(dur, trimState.start));
    const e = Math.max(s, Math.min(dur, trimState.end));
    const cuts = getActiveCutSegmentsInBounds().sort((a, b) => a[0] - b[0]);
    const merged = [];
    for (const [cs, ce] of cuts) {
      if (!merged.length || cs > merged[merged.length - 1][1]) {
        merged.push([cs, ce]);
      } else {
        merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], ce);
      }
    }
    let kept = 0;
    let cur = s;
    for (const [cs, ce] of merged) {
      if (cs > cur) kept += cs - cur;
      cur = Math.max(cur, ce);
    }
    if (cur < e) kept += e - cur;
    return Math.max(0, kept);
  }

  function isTrimRangeModified() {
    if (trimState.duration <= 0) return false;
    return trimState.start > 0.25 || (trimState.duration - trimState.end) > 0.25;
  }

  function positionTrimPills() {
    if (!el.trimTrackRail || !el.trimPillStartWrap || !el.trimPillEndWrap || trimState.duration <= 0) return;
    const railW = el.trimTrackRail.getBoundingClientRect().width;
    if (railW <= 20) return;

    const pStartW = Math.max(40, el.trimPillStartWrap.getBoundingClientRect().width || 44);
    const pEndW = Math.max(40, el.trimPillEndWrap.getBoundingClientRect().width || 44);

    let x1 = (trimState.start / trimState.duration) * railW;
    let x2 = (trimState.end / trimState.duration) * railW;

    x1 = Math.max(pStartW / 2, Math.min(railW - pStartW / 2, x1));
    x2 = Math.max(pEndW / 2, Math.min(railW - pEndW / 2, x2));

    const minSep = (pStartW + pEndW) / 2 + 6;
    if (x2 - x1 < minSep) {
      const mid = (x1 + x2) / 2;
      x1 = mid - minSep / 2;
      x2 = mid + minSep / 2;
      if (x1 < pStartW / 2) {
        const shift = pStartW / 2 - x1;
        x1 += shift;
        x2 += shift;
      }
      if (x2 > railW - pEndW / 2) {
        const shift = x2 - (railW - pEndW / 2);
        x1 = Math.max(pStartW / 2, x1 - shift);
        x2 -= shift;
      }
    }

    el.trimPillStartWrap.style.left = `${x1}px`;
    el.trimPillEndWrap.style.left = `${x2}px`;
  }

  function updateTrimmerVisuals() {
    const dur = trimState.duration;
    if (dur <= 0) return;

    const startPct = Math.max(0, Math.min(100, (trimState.start / dur) * 100));
    const endPct = Math.max(startPct, Math.min(100, (trimState.end / dur) * 100));

    if (el.trimHandleStart) {
      el.trimHandleStart.style.left = `${startPct}%`;
      el.trimHandleStart.setAttribute('aria-valuemin', '0');
      el.trimHandleStart.setAttribute('aria-valuemax', String(Math.round(trimState.end)));
      el.trimHandleStart.setAttribute('aria-valuenow', String(Math.round(trimState.start)));
    }
    if (el.trimHandleEnd) {
      el.trimHandleEnd.style.left = `${endPct}%`;
      el.trimHandleEnd.setAttribute('aria-valuemin', String(Math.round(trimState.start)));
      el.trimHandleEnd.setAttribute('aria-valuemax', String(Math.round(dur)));
      el.trimHandleEnd.setAttribute('aria-valuenow', String(Math.round(trimState.end)));
    }
    if (el.trimMaskLeft) el.trimMaskLeft.style.width = `${startPct}%`;
    if (el.trimMaskRight) el.trimMaskRight.style.width = `${Math.max(0, 100 - endPct)}%`;
    if (el.trimSelectionBar) {
      el.trimSelectionBar.style.left = `${startPct}%`;
      el.trimSelectionBar.style.width = `${Math.max(0, endPct - startPct)}%`;
    }

    const forceHrs = dur >= 3600;
    const startModified = trimState.start > 0.25;
    const endModified = (dur - trimState.end) > 0.25;
    const rangeModified = startModified || endModified;
    if (el.trimStage) {
      el.trimStage.classList.toggle('is-modified', rangeModified);
    }
    if (el.trimHandleStart) {
      el.trimHandleStart.classList.toggle('modified', startModified);
    }
    if (el.trimHandleEnd) {
      el.trimHandleEnd.classList.toggle('modified', endModified);
    }
    if (el.trimPillStart && trimState.editing !== 'start') {
      el.trimPillStart.textContent = formatTrimTime(trimState.start, forceHrs);
      el.trimPillStart.classList.toggle('modified', startModified);
    }
    if (el.trimPillEnd && trimState.editing !== 'end') {
      el.trimPillEnd.textContent = formatTrimTime(trimState.end, forceHrs);
      el.trimPillEnd.classList.toggle('modified', endModified);
    }

    positionTrimPills();

    // Quiet micro-footer: hidden unless trimmed OR SponsorBlock segments exist
    const cuttableSb = trimState.sbSegments.filter((s) => s.cuttable);
    const activeCuts = getActiveCutSegmentsInBounds();
    const hasAnySb = trimState.sbSegments.length > 0;
    const showMeta = rangeModified || hasAnySb || trimState.sbCutIds.size > 0;

    if (el.trimMetaBar) {
      el.trimMetaBar.classList.toggle('hidden', !showMeta);
    }
    if (showMeta && el.trimRangeSummary) {
      const kept = computeClientKeptDuration();
      const parts = [];
      if (rangeModified) {
        parts.push(`Отрезок ${formatTrimTime(trimState.start, forceHrs)}–${formatTrimTime(trimState.end, forceHrs)} (${formatTrimTime(kept, forceHrs)})`);
      } else if (activeCuts.length > 0) {
        parts.push(`Итого: ${formatTrimTime(kept, forceHrs)} (вырезано ${activeCuts.length})`);
      } else if (hasAnySb) {
        parts.push(`SponsorBlock: ${trimState.sbSegments.length} сегм.`);
      }
      if (rangeModified && activeCuts.length > 0) {
        parts.push(`−SB: ${activeCuts.length}`);
      }
      el.trimRangeSummary.textContent = parts.join(' │ ');
    }

    if (el.btnTrimSbToggle) {
      if (cuttableSb.length > 0) {
        const allActive = cuttableSb.every((s) => trimState.sbCutIds.has(s.id));
        const cutCount = trimState.sbCutIds.size;
        el.btnTrimSbToggle.classList.remove('hidden');
        el.btnTrimSbToggle.classList.toggle('active', cutCount > 0);
        el.btnTrimSbToggle.textContent = cutCount > 0
          ? `[SB: вырезка ${cutCount}/${cuttableSb.length}]`
          : `[SB: вырезать ${cuttableSb.length}]`;
        el.btnTrimSbToggle.title = allActive
          ? 'Отключить вырезку всех SponsorBlock сегментов'
          : 'Вырезать все рекламные/вспомогательные сегменты SponsorBlock';
      } else {
        el.btnTrimSbToggle.classList.add('hidden');
      }
    }

    if (el.btnTrimReset) {
      el.btnTrimReset.classList.toggle('hidden', !rangeModified && trimState.sbCutIds.size === 0);
    }
  }

  function startTrimInlineEdit(which) {
    if (trimState.duration <= 0) return;
    cancelTrimInlineEdit();
    trimState.editing = which;
    const isStart = which === 'start';
    const pillBtn = isStart ? el.trimPillStart : el.trimPillEnd;
    const inp = isStart ? el.trimInputStart : el.trimInputEnd;
    if (!pillBtn || !inp) return;

    pillBtn.classList.add('hidden');
    inp.classList.remove('hidden', 'error');
    inp.value = formatTrimTime(isStart ? trimState.start : trimState.end, trimState.duration >= 3600);
    positionTrimPills();
    inp.focus();
    inp.select();
  }

  function cancelTrimInlineEdit() {
    if (!trimState.editing) return;
    const which = trimState.editing;
    trimState.editing = null;
    if (el.trimPillStart) el.trimPillStart.classList.remove('hidden');
    if (el.trimPillEnd) el.trimPillEnd.classList.remove('hidden');
    if (el.trimInputStart) el.trimInputStart.classList.add('hidden');
    if (el.trimInputEnd) el.trimInputEnd.classList.add('hidden');
    if (which && trimState.duration > 0) {
      updateTrimmerVisuals();
    }
  }

  function commitTrimInlineEdit(which) {
    if (trimState.editing !== which) return;
    const isStart = which === 'start';
    const inp = isStart ? el.trimInputStart : el.trimInputEnd;
    const parsed = parseTrimTimeInput(inp ? inp.value : '', trimState.duration);
    if (parsed === null) {
      if (inp) inp.classList.add('error');
      showToast('Введите время в формате MM:SS или секунды', 'err', 2400);
      cancelTrimInlineEdit();
      return;
    }
    const minGap = Math.min(1, trimState.duration);
    if (isStart) {
      trimState.start = Math.max(0, Math.min(trimState.end - minGap, parsed));
    } else {
      trimState.end = Math.min(trimState.duration, Math.max(trimState.start + minGap, parsed));
    }
    cancelTrimInlineEdit();
    updateTrimmerVisuals();
    updateFormatDynamicSizes();
    scheduleWindowHeightSync(false);
  }

  function bindTrimPillEditor(which, pillBtn, inp) {
    if (!pillBtn || !inp) return;
    pillBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      startTrimInlineEdit(which);
    });
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        e.stopPropagation();
        commitTrimInlineEdit(which);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        cancelTrimInlineEdit();
      }
    });
    inp.addEventListener('blur', () => {
      if (trimState.editing === which) {
        commitTrimInlineEdit(which);
      }
    });
  }
  bindTrimPillEditor('start', el.trimPillStart, el.trimInputStart);
  bindTrimPillEditor('end', el.trimPillEnd, el.trimInputEnd);

  function bindTrimHandle(which, handleEl) {
    if (!handleEl) return;
    handleEl.addEventListener('pointerdown', (e) => {
      if (trimState.duration <= 0) return;
      if (e.detail >= 2) return; // Allow double-click on track to select chapter cleanly
      e.preventDefault();
      e.stopPropagation();
      cancelTrimInlineEdit();
      hideTrimTooltip();
      trimState.dragging = which;
      handleEl.classList.add('dragging');
      if (el.trimStage) el.trimStage.classList.add('is-dragging');
      try { handleEl.setPointerCapture(e.pointerId); } catch (_) {}
    });

    handleEl.addEventListener('pointermove', (e) => {
      if (trimState.dragging !== which || trimState.duration <= 0 || !el.trimTrackRail) return;
      const rect = el.trimTrackRail.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const rawSec = ratio * trimState.duration;
      const snapped = snapTrimTime(rawSec, e.altKey);
      const minGap = Math.min(1, trimState.duration);

      if (which === 'start') {
        trimState.start = Math.max(0, Math.min(trimState.end - minGap, snapped.value));
      } else {
        trimState.end = Math.min(trimState.duration, Math.max(trimState.start + minGap, snapped.value));
      }

      flashSnapGuide(snapped.snapped ? snapped.snapSec : null, handleEl);
      updateTrimmerVisuals();
      updateFormatDynamicSizes();
    });

    const endDrag = (e) => {
      if (trimState.dragging !== which) return;
      trimState.dragging = null;
      handleEl.classList.remove('dragging', 'snapped');
      if (el.trimStage) el.trimStage.classList.remove('is-dragging');
      if (el.trimSnapGuide) el.trimSnapGuide.classList.add('hidden');
      try { handleEl.releasePointerCapture(e.pointerId); } catch (_) {}
      scheduleWindowHeightSync(false);
    };
    handleEl.addEventListener('pointerup', endDrag);
    handleEl.addEventListener('pointercancel', endDrag);

    handleEl.addEventListener('keydown', (e) => {
      if (trimState.duration <= 0) return;
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        e.preventDefault();
        e.stopPropagation();
        const step = e.shiftKey ? 5 : 1;
        const delta = e.key === 'ArrowRight' ? step : -step;
        const minGap = Math.min(1, trimState.duration);
        if (which === 'start') {
          trimState.start = Math.max(0, Math.min(trimState.end - minGap, trimState.start + delta));
        } else {
          trimState.end = Math.min(trimState.duration, Math.max(trimState.start + minGap, trimState.end + delta));
        }
        updateTrimmerVisuals();
        updateFormatDynamicSizes();
      }
    });
  }
  bindTrimHandle('start', el.trimHandleStart);
  bindTrimHandle('end', el.trimHandleEnd);

  if (el.trimTrackWrap) {
    el.trimTrackWrap.addEventListener('click', (e) => {
      if (trimState.duration <= 0 || !el.trimTrackRail) return;
      if (e.detail >= 2) return;
      if (e.target.closest('.trim-handle') || e.target.closest('.trim-sb-seg') || e.target.closest('.trim-sb-poi')) {
        return;
      }
      const rect = el.trimTrackRail.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const snapped = snapTrimTime(ratio * trimState.duration, e.altKey);
      const targetSec = snapped.value;
      const distStart = Math.abs(targetSec - trimState.start);
      const distEnd = Math.abs(targetSec - trimState.end);
      const minGap = Math.min(1, trimState.duration);

      if (distStart <= distEnd) {
        trimState.start = Math.max(0, Math.min(trimState.end - minGap, targetSec));
      } else {
        trimState.end = Math.min(trimState.duration, Math.max(trimState.start + minGap, targetSec));
      }
      updateTrimmerVisuals();
      updateFormatDynamicSizes();
      scheduleWindowHeightSync(false);
    });

    el.trimTrackWrap.addEventListener('dblclick', (e) => {
      if (trimState.duration <= 0 || !el.trimTrackRail || !trimState.chapters.length) return;
      if (e.target.closest('.trim-sb-seg') || e.target.closest('.trim-sb-poi')) return;
      const rect = el.trimTrackRail.getBoundingClientRect();
      if (rect.width <= 0) return;
      const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
      const clickSec = ratio * trimState.duration;
      const ch = trimState.chapters.find((c) => clickSec >= c.start_time && clickSec <= c.end_time);
      if (!ch) return;
      e.preventDefault();
      e.stopPropagation();
      const dur = trimState.duration;
      const s = Math.max(0, Math.min(dur, Number(ch.start_time) || 0));
      const en = Math.max(s + Math.min(1, dur), Math.min(dur, Number(ch.end_time) || dur));
      trimState.start = s;
      trimState.end = en;
      updateTrimmerVisuals();
      updateFormatDynamicSizes();
      scheduleWindowHeightSync(false);
    });
  }

  if (el.btnTrimSbToggle) {
    el.btnTrimSbToggle.addEventListener('click', () => {
      const cuttable = trimState.sbSegments.filter((s) => s.cuttable);
      if (!cuttable.length) return;
      const anyActive = trimState.sbCutIds.size > 0;
      if (anyActive) {
        trimState.sbCutIds.clear();
      } else {
        cuttable.forEach((s) => trimState.sbCutIds.add(s.id));
      }
      renderTrimSponsorBlock();
      updateTrimmerVisuals();
      updateFormatDynamicSizes();
    });
  }

  if (el.btnTrimReset) {
    el.btnTrimReset.addEventListener('click', () => {
      if (trimState.duration <= 0) return;
      trimState.start = 0;
      trimState.end = trimState.duration;
      trimState.sbCutIds.clear();
      renderTrimSponsorBlock();
      updateTrimmerVisuals();
      updateFormatDynamicSizes();
      scheduleWindowHeightSync(false);
    });
  }

  function getActiveTrimOpts(optMeta) {
    if (trimState.duration <= 0) return null;
    if (optMeta && optMeta.type === 'thumbnail') return null;
    const cuts = getActiveCutSegmentsInBounds();
    const modified = isTrimRangeModified();
    if (!modified && cuts.length === 0) return null;

    const kept = computeClientKeptDuration();
    if (kept <= 0.15) {
      showToast('Вырезан весь отрезок — нечего сохранять', 'err', 3000);
      return false;
    }
    return {
      start: Number(trimState.start.toFixed(3)),
      end: Number(trimState.end.toFixed(3)),
      cut_segments: cuts,
    };
  }

  function updateFormatDynamicSizes() {
    if (!el.formatOptionsContainer) return;
    const dur = trimState.duration;
    const ratio = dur > 0 ? Math.max(0.01, Math.min(1, computeClientKeptDuration() / dur)) : 1;
    const scaled = ratio < 0.995;

    el.formatOptionsContainer.querySelectorAll('[data-base-bytes]').forEach((node) => {
      const baseBytes = Number(node.getAttribute('data-base-bytes')) || 0;
      const origText = node.getAttribute('data-orig-size') || '';
      const bracketed = node.getAttribute('data-bracketed') === '1';
      if (baseBytes <= 0 || !origText) return;
      if (!scaled) {
        node.textContent = bracketed ? `[${origText}]` : origText;
      } else {
        const est = formatBytesRu(baseBytes * ratio);
        node.textContent = bracketed ? `[~${est}]` : `~${est}`;
      }
    });
  }

  // --------------------------------------------------------------------------
  // Screen 3: Format Selection (with Compact Horizontal Rare Formats)
  // --------------------------------------------------------------------------
  async function loadFormatThumbnail(url, isSquare, durationStr) {
    if (!el.mediaThumbBox || !el.mediaCardThumb) return;
    appState.thumbReqSeq += 1;
    const mySeq = appState.thumbReqSeq;

    el.mediaCardThumb.classList.remove('loaded');
    el.mediaCardThumb.removeAttribute('src');
    el.mediaThumbBox.classList.toggle('square', Boolean(isSquare));

    if (!url) {
      el.mediaThumbBox.classList.add('hidden');
      return;
    }

    el.mediaThumbBox.classList.remove('hidden');
    if (el.mediaThumbDuration) {
      const hasDur = Boolean(durationStr && durationStr !== '00:00');
      el.mediaThumbDuration.textContent = durationStr || '';
      el.mediaThumbDuration.classList.toggle('hidden', !hasDur);
    }

    try {
      const res = await window.pywebview.api.fetch_thumbnail_data_uri(url);
      if (mySeq !== appState.thumbReqSeq) return;
      if (res && res.success && res.data_uri) {
        el.mediaCardThumb.onload = () => {
          if (mySeq === appState.thumbReqSeq) {
            el.mediaCardThumb.classList.add('loaded');
          }
        };
        el.mediaCardThumb.src = res.data_uri;
      } else {
        el.mediaThumbBox.classList.add('hidden');
      }
    } catch (_) {
      if (mySeq === appState.thumbReqSeq) {
        el.mediaThumbBox.classList.add('hidden');
      }
    }
  }

  function isPrimaryVideoOption(opt, idxInList, allVOpts) {
    if (opt.is_recommended) return true;
    const h = Number(opt.height) || 0;
    if (h >= 720) return true;
    // Always keep at least the first video option as a primary row if all resolutions are < 720p
    if (idxInList === 0 && !allVOpts.some((v) => v.is_recommended || (Number(v.height) || 0) >= 720)) {
      return true;
    }
    return false;
  }

  function isPrimaryAudioOption(opt) {
    if (opt.is_recommended) return true;
    const tf = String((opt.extra && opt.extra.target_format) || '').toLowerCase();
    if (tf === 'opus' || tf === 'mp3') return true;
    if (opt.extra && Array.isArray(opt.extra.mp3_variants) && opt.extra.mp3_variants.length > 0) return true;
    return false;
  }

  function getCompactChipDisplayName(opt, section) {
    if (section === 'video') {
      if (opt.height) {
        const fpsPart = opt.fps && Number(opt.fps) >= 50 ? `${Math.round(opt.fps)}` : '';
        return `${opt.height}p${fpsPart ? ` ${fpsPart}fps` : ''}`;
      }
      return opt.label;
    }
    if (section === 'audio') {
      const tf = String((opt.extra && opt.extra.target_format) || '').toUpperCase();
      if (tf === 'M4A' || tf === 'AAC') return 'M4A';
      if (tf === 'WAV') return 'WAV';
      if (tf === 'FLAC') return 'FLAC';
      if (tf) return tf;
      return opt.label.replace(/^[^→]+→\s*/, '');
    }
    if (section === 'thumbnail') {
      const m = String(opt.label || '').match(/\(([^)]+)\)/);
      if (m && m[1]) return m[1].replace(/\s*—\s*/g, ' • ');
      return opt.label;
    }
    return opt.label;
  }

  function renderFormatSelection(summary) {
    appState.currentSummary = summary;
    el.mediaCardTitle.textContent = summary.title || 'Без названия';
    el.mediaCardMeta.textContent = `Автор: ${summary.author || 'Неизвестен'} │ Длительность: ${summary.duration_str || '00:00'}`;
    const isMusic =
      summary.platform === 'youtube_music' ||
      summary.media_type === 'track' ||
      summary.media_type === 'audio';
    loadFormatThumbnail(summary.thumbnail_url || '', isMusic, summary.duration_str || '');
    initTrimmerForSummary(summary);

    el.formatOptionsContainer.innerHTML = '';
    appState.optionsMap = {};

    let idx = 1;
    let recIdx = 1;
    const vOpts = summary.video_options || [];
    if (vOpts.length > 0) {
      const grp = createFormatGroup('Видео:');
      const primaryV = [];
      const rareV = [];
      vOpts.forEach((opt, i) => {
        if (isPrimaryVideoOption(opt, i, vOpts)) primaryV.push(opt);
        else rareV.push(opt);
      });

      primaryV.forEach((opt) => {
        if (opt.is_recommended) recIdx = idx;
        appState.optionsMap[idx] = opt;
        grp.appendChild(createFormatRow(idx, opt));
        idx++;
      });

      if (rareV.length >= 2) {
        const compactRow = createCompactFormatRow(idx, rareV, 'Другие:', 'video');
        grp.appendChild(compactRow);
        idx++;
      } else {
        rareV.forEach((opt) => {
          appState.optionsMap[idx] = opt;
          grp.appendChild(createFormatRow(idx, opt));
          idx++;
        });
      }
      el.formatOptionsContainer.appendChild(grp);
    }

    const aOpts = summary.audio_menu_options || summary.audio_options || [];
    if (aOpts.length > 0) {
      const grp = createFormatGroup('Аудио:');
      const primaryA = [];
      const rareA = [];
      aOpts.forEach((opt) => {
        if (isPrimaryAudioOption(opt)) primaryA.push(opt);
        else rareA.push(opt);
      });

      primaryA.forEach((opt) => {
        if (opt.is_recommended && !vOpts.some((v) => v.is_recommended)) recIdx = idx;
        appState.optionsMap[idx] = opt;
        grp.appendChild(createFormatRow(idx, opt));
        idx++;
      });

      if (rareA.length >= 2) {
        const srcCodec = (rareA[0].extra && rareA[0].extra.source_codec) || 'Opus';
        const compactRow = createCompactFormatRow(idx, rareA, `${srcCodec} →`, 'audio');
        grp.appendChild(compactRow);
        idx++;
      } else {
        rareA.forEach((opt) => {
          appState.optionsMap[idx] = opt;
          grp.appendChild(createFormatRow(idx, opt));
          idx++;
        });
      }
      el.formatOptionsContainer.appendChild(grp);
    }

    const tOpts = summary.thumbnail_options || [];
    if (tOpts.length > 0) {
      const grp = createFormatGroup('Превью / Обложки:');
      if (tOpts.length >= 2) {
        grp.appendChild(createCompactFormatRow(idx, tOpts, 'Обложка:', 'thumbnail'));
        idx++;
      } else {
        tOpts.forEach((opt) => {
          appState.optionsMap[idx] = opt;
          grp.appendChild(createFormatRow(idx, opt));
          idx++;
        });
      }
      el.formatOptionsContainer.appendChild(grp);
    }

    const total = idx - 1;
    appState.defaultOptionIdx = recIdx;
    appState.selectedOptionIdx = recIdx;
    el.formatPromptRange.textContent = `[1-${total}, Enter для #${recIdx}, 0 для отмены]`;
    el.formatChoiceInput.value = '';
    highlightSelectedRow(recIdx);
    updateFormatDynamicSizes();
  }

  function createFormatGroup(title) {
    const grp = document.createElement('div');
    grp.className = 'format-group';
    const t = document.createElement('div');
    t.className = 'format-group-title cyan-text';
    t.textContent = `  ${title}`;
    grp.appendChild(t);
    return grp;
  }

  function createFormatRow(idx, opt) {
    const row = document.createElement('div');
    row.className = 'format-row';
    row.setAttribute('data-idx', idx);
    row.innerHTML = `<span class="format-row-num">  ${idx}.</span><span class="format-row-label"></span>`;
    const labelEl = row.querySelector('.format-row-label');
    labelEl.textContent = opt.label;

    const variants = opt.extra && Array.isArray(opt.extra.mp3_variants) ? opt.extra.mp3_variants : null;
    let szEl = null;

    if (variants && variants.length > 0) {
      const cellsWrap = document.createElement('span');
      cellsWrap.className = 'format-mp3-cells';
      const activeKey = (opt.extra && opt.extra.active_variant) || variants[0].key;
      opt._activeVariant = variants.find((v) => v.key === activeKey) || variants[0];

      variants.forEach((variant) => {
        const cell = document.createElement('button');
        cell.type = 'button';
        cell.className = 'format-mp3-cell' + (variant.key === opt._activeVariant.key ? ' active' : '');
        cell.setAttribute('data-variant', variant.key);
        cell.textContent = variant.key;
        cell.title = `${variant.label} (${variant.filesize_str})`;
        cell.addEventListener('click', (e) => {
          e.stopPropagation();
          setRowActiveMp3Variant(row, opt, variant.key);
          appState.selectedOptionIdx = idx;
          highlightSelectedRow(idx);
          requestStartDownload(variant.id, variant.label, opt);
        });
        cellsWrap.appendChild(cell);
      });
      labelEl.appendChild(cellsWrap);
    }

    const initSizeStr = (opt._activeVariant && opt._activeVariant.filesize_str) || opt.filesize_str;
    const initBytes = (opt._activeVariant && Number(opt._activeVariant.filesize_bytes)) || Number(opt.filesize_bytes) || 0;
    if (initSizeStr && initSizeStr !== 'Размер не указан') {
      szEl = document.createElement('span');
      szEl.className = 'format-row-size';
      szEl.textContent = `[${initSizeStr}]`;
      if (opt.type !== 'thumbnail' && initBytes > 0) {
        szEl.setAttribute('data-base-bytes', String(initBytes));
        szEl.setAttribute('data-orig-size', initSizeStr);
        szEl.setAttribute('data-bracketed', '1');
      }
      row.appendChild(szEl);
    }
    if (opt.is_recommended) {
      const rec = document.createElement('span');
      rec.className = 'format-row-rec';
      rec.textContent = '*Рекомендуется';
      row.appendChild(rec);
    }
    row.addEventListener('click', () => chooseFormatIndex(idx));
    return row;
  }

  function createCompactFormatRow(idx, opts, prefixText, section) {
    const groupMeta = {
      _isCompactGroup: true,
      _chips: opts,
      _activeChipIdx: 0,
      id: opts[0].id,
      label: opts[0].label,
      type: opts[0].type,
    };
    appState.optionsMap[idx] = groupMeta;

    const row = document.createElement('div');
    row.className = 'format-row format-row-compact';
    row.setAttribute('data-idx', idx);
    row.innerHTML = `<span class="format-row-num">  ${idx}.</span><span class="format-row-label"></span>`;
    const labelEl = row.querySelector('.format-row-label');

    if (prefixText) {
      const pref = document.createElement('span');
      pref.className = 'format-compact-prefix';
      pref.textContent = prefixText;
      labelEl.appendChild(pref);
    }

    const chipsWrap = document.createElement('span');
    chipsWrap.className = 'format-chips-wrap';

    opts.forEach((opt, chipIdx) => {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'format-chip' + (chipIdx === 0 ? ' active' : '');
      chip.setAttribute('data-chip-idx', String(chipIdx));
      chip.title = opt.filesize_str && opt.filesize_str !== 'Размер не указан'
        ? `${opt.label} [${opt.filesize_str}]`
        : opt.label;

      const nameEl = document.createElement('span');
      nameEl.className = 'format-chip-name';
      nameEl.textContent = getCompactChipDisplayName(opt, section);
      chip.appendChild(nameEl);

      if (opt.filesize_str && opt.filesize_str !== 'Размер не указан') {
        const sizeEl = document.createElement('span');
        sizeEl.className = 'format-chip-size';
        sizeEl.textContent = opt.filesize_str;
        const b = Number(opt.filesize_bytes) || 0;
        if (opt.type !== 'thumbnail' && b > 0) {
          sizeEl.setAttribute('data-base-bytes', String(b));
          sizeEl.setAttribute('data-orig-size', opt.filesize_str);
          sizeEl.setAttribute('data-bracketed', '0');
        }
        chip.appendChild(sizeEl);
      }

      chip.addEventListener('click', (e) => {
        e.stopPropagation();
        setRowActiveCompactChip(row, groupMeta, chipIdx);
        appState.selectedOptionIdx = idx;
        highlightSelectedRow(idx);
        requestStartDownload(opt.id, opt.label, opt);
      });
      chipsWrap.appendChild(chip);
    });

    labelEl.appendChild(chipsWrap);
    row.addEventListener('click', () => chooseFormatIndex(idx));
    return row;
  }

  function setRowActiveCompactChip(row, groupMeta, chipIdx) {
    if (!groupMeta || !Array.isArray(groupMeta._chips) || !groupMeta._chips.length) return;
    const clamped = ((chipIdx % groupMeta._chips.length) + groupMeta._chips.length) % groupMeta._chips.length;
    const chosen = groupMeta._chips[clamped];
    groupMeta._activeChipIdx = clamped;
    groupMeta.id = chosen.id;
    groupMeta.label = chosen.label;
    groupMeta.type = chosen.type;
    if (row) {
      row.querySelectorAll('.format-chip').forEach((c) => {
        c.classList.toggle('active', Number(c.getAttribute('data-chip-idx')) === clamped);
      });
    }
  }

  function setRowActiveMp3Variant(row, opt, variantKey) {
    const variants = opt && opt.extra && Array.isArray(opt.extra.mp3_variants) ? opt.extra.mp3_variants : null;
    if (!variants) return;
    const found = variants.find((v) => v.key === variantKey);
    if (!found) return;
    opt._activeVariant = found;
    opt.extra.active_variant = found.key;
    opt.id = found.id;
    if (row) {
      row.querySelectorAll('.format-mp3-cell').forEach((c) => {
        c.classList.toggle('active', c.getAttribute('data-variant') === found.key);
      });
      const szEl = row.querySelector('.format-row-size');
      if (szEl && found.filesize_str && found.filesize_str !== 'Размер не указан') {
        const b = Number(found.filesize_bytes) || 0;
        if (b > 0) {
          szEl.setAttribute('data-base-bytes', String(b));
          szEl.setAttribute('data-orig-size', found.filesize_str);
          szEl.setAttribute('data-bracketed', '1');
        }
        szEl.textContent = `[${found.filesize_str}]`;
        updateFormatDynamicSizes();
      }
    }
  }

  function stepSelectedRowChip(delta) {
    const opt = appState.optionsMap[appState.selectedOptionIdx];
    if (!opt) return false;
    const row = document.querySelector(`.format-row[data-idx="${appState.selectedOptionIdx}"]`);
    if (opt._isCompactGroup && Array.isArray(opt._chips) && opt._chips.length > 1) {
      setRowActiveCompactChip(row, opt, (opt._activeChipIdx || 0) + delta);
      return true;
    }
    if (opt.extra && Array.isArray(opt.extra.mp3_variants) && opt.extra.mp3_variants.length > 1) {
      const variants = opt.extra.mp3_variants;
      const curKey = (opt._activeVariant && opt._activeVariant.key) || opt.extra.active_variant || variants[0].key;
      const curIdx = variants.findIndex((v) => v.key === curKey);
      const nextIdx = (curIdx + delta + variants.length) % variants.length;
      setRowActiveMp3Variant(row, opt, variants[nextIdx].key);
      return true;
    }
    return false;
  }

  function highlightSelectedRow(idx) {
    document.querySelectorAll('.format-row').forEach((r) => {
      const match = parseInt(r.getAttribute('data-idx'), 10) === idx;
      r.classList.toggle('selected', match);
      if (match) r.scrollIntoView({ block: 'nearest' });
    });
  }

  function chooseFormatIndex(idx) {
    if (idx === 0) { showScreen(el.screenInput); return; }
    const opt = appState.optionsMap[idx];
    if (opt) {
      if (opt._isCompactGroup && Array.isArray(opt._chips)) {
        const chosen = opt._chips[opt._activeChipIdx || 0] || opt._chips[0];
        if (chosen) requestStartDownload(chosen.id, chosen.label, chosen);
        return;
      }
      const chosenId = (opt._activeVariant && opt._activeVariant.id) || opt.id;
      const chosenLabel = (opt._activeVariant && opt._activeVariant.label) || opt.label;
      requestStartDownload(chosenId, chosenLabel, opt);
    }
  }

  el.btnFormatSubmit.addEventListener('click', () => {
    const val = el.formatChoiceInput.value.trim();
    chooseFormatIndex(val ? parseInt(val, 10) : appState.defaultOptionIdx);
  });
  el.btnFormatCancel.addEventListener('click', () => showScreen(el.screenInput));

  el.formatChoiceInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      const val = el.formatChoiceInput.value.trim();
      chooseFormatIndex(val ? parseInt(val, 10) : appState.selectedOptionIdx);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      showScreen(el.screenInput);
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      const total = Object.keys(appState.optionsMap).length;
      if (appState.selectedOptionIdx < total) {
        appState.selectedOptionIdx++;
        highlightSelectedRow(appState.selectedOptionIdx);
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (appState.selectedOptionIdx > 1) {
        appState.selectedOptionIdx--;
        highlightSelectedRow(appState.selectedOptionIdx);
      }
    } else if (e.key === 'ArrowLeft' && !el.formatChoiceInput.value) {
      if (stepSelectedRowChip(-1)) e.preventDefault();
    } else if (e.key === 'ArrowRight' && !el.formatChoiceInput.value) {
      if (stepSelectedRowChip(1)) e.preventDefault();
    }
  });

  // --------------------------------------------------------------------------
  // Screen 4: Download Execution & Active Download Guard
  // --------------------------------------------------------------------------
  function requestStartDownload(formatId, formatLabel, optMeta = null) {
    const trimOpts = getActiveTrimOpts(optMeta);
    if (trimOpts === false) return; // 100% cut validation error already surfaced
    if (appState.isDownloading) {
      showConfirmModal(
        'Сейчас уже идет активная загрузка. Отменить текущую и начать новую?',
        () => executeDownload(formatId, formatLabel, trimOpts),
        () => showScreen(el.screenDownloading)
      );
      return;
    }
    executeDownload(formatId, formatLabel, trimOpts);
  }

  async function executeDownload(formatId, formatLabel, trimOpts = null) {
    let displayLabel = formatLabel || 'Формат';
    if (trimOpts) {
      const parts = [];
      const forceHrs = trimState.duration >= 3600;
      if (trimOpts.start > 0.25 || (trimState.duration - trimOpts.end) > 0.25) {
        parts.push(`${formatTrimTime(trimOpts.start, forceHrs)}–${formatTrimTime(trimOpts.end, forceHrs)}`);
      }
      if (Array.isArray(trimOpts.cut_segments) && trimOpts.cut_segments.length > 0) {
        parts.push(`-SB:${trimOpts.cut_segments.length}`);
      }
      if (parts.length > 0) displayLabel = `${displayLabel} [${parts.join(' | ')}]`;
    }
    el.downloadingFormatLabel.textContent = displayLabel;
    resetProgressBar();
    appState.isDownloading = true;
    showScreen(el.screenDownloading);

    try {
      const res = trimOpts
        ? await window.pywebview.api.start_download(formatId, trimOpts)
        : await window.pywebview.api.start_download(formatId);
      if (!res || !res.success) {
        appState.isDownloading = false;
        showError((res && res.error) || 'Не удалось начать загрузку');
        return;
      }
      appState.activeDownloadId = res.download_id;
    } catch (e) {
      appState.isDownloading = false;
      showError(String(e));
    }
  }

  function resetProgressBar() {
    el.barFill.textContent = '';
    el.barEmpty.textContent = '-'.repeat(30);
    el.barPercent.textContent = '0%';
    el.barSpeed.textContent = '0.0 МБ/с';
    el.barEta.textContent = 'ETA 00:00';
    el.barStep.textContent = 'Инициализация параметров...';
  }

  window.onDownloadProgress = function (data) {
    if (!data || (data.download_id && appState.activeDownloadId && data.download_id !== appState.activeDownloadId)) return;
    const pct = Math.max(0, Math.min(100, Number(data.pct) || 0));
    const displayPct = Math.round(pct);
    const filled = Math.round(30 * (pct / 100));
    el.barFill.textContent = '█'.repeat(filled);
    el.barEmpty.textContent = '-'.repeat(30 - filled);
    el.barPercent.textContent = `${displayPct}%`;
    if (data.speed_str) el.barSpeed.textContent = data.speed_str;
    if (data.eta_str) {
      const isProc = data.status === 'PROCESSING' || data.status === 'FINALIZING';
      el.barEta.textContent = isProc ? `Время ${data.eta_str}` : `ETA ${data.eta_str}`;
    }
    if (data.step_desc) el.barStep.textContent = data.step_desc;
  };

  function cancelAutoCloseTimer() {
    if (appState.autoCloseTimer) {
      clearInterval(appState.autoCloseTimer);
      appState.autoCloseTimer = null;
    }
    appState.autoCloseRemaining = 0;
    if (el.completeAutoCloseBar) {
      el.completeAutoCloseBar.classList.add('hidden');
    }
  }

  function scheduleAutoCloseAfterDownload() {
    cancelAutoCloseTimer();
    const mode = String((appState.config && appState.config.auto_close_after_download) || 'never').toLowerCase();
    if (mode === 'never') return;
    if (mode === 'immediate') {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.window_hide) {
        window.pywebview.api.window_hide();
      }
      return;
    }
    const seconds = parseInt(mode, 10);
    if (!Number.isFinite(seconds) || seconds <= 0) return;

    appState.autoCloseRemaining = seconds;
    if (el.completeAutoCloseText) {
      el.completeAutoCloseText.textContent = `Окно закроется через ${appState.autoCloseRemaining} с...`;
    }
    if (el.completeAutoCloseBar) {
      el.completeAutoCloseBar.classList.remove('hidden');
    }
    scheduleWindowHeightSync(false);

    appState.autoCloseTimer = setInterval(() => {
      if (getActiveScreen() !== el.screenComplete) {
        cancelAutoCloseTimer();
        return;
      }
      appState.autoCloseRemaining -= 1;
      if (appState.autoCloseRemaining <= 0) {
        cancelAutoCloseTimer();
        if (window.pywebview && window.pywebview.api && window.pywebview.api.window_hide) {
          window.pywebview.api.window_hide();
        }
        return;
      }
      if (el.completeAutoCloseText) {
        el.completeAutoCloseText.textContent = `Окно закроется через ${appState.autoCloseRemaining} с...`;
      }
    }, 1000);
  }

  window.onDownloadComplete = function (result) {
    if (!result || (result.download_id && appState.activeDownloadId && result.download_id !== appState.activeDownloadId)) return;
    appState.isDownloading = false;
    if (result.success) {
      appState.lastFilepath = result.filepath;
      el.completeElapsed.textContent = result.elapsed || '0.0';
      el.completeFilepath.textContent = result.filepath || 'Готово';
      showScreen(el.screenComplete);
      if (result.copied_to_clipboard) {
        showToast('Файл скопирован в буфер обмена', 'ok');
      }
      scheduleAutoCloseAfterDownload();
    } else {
      showError(result.error || 'Ошибка загрузки');
    }
  };

  async function cancelActiveDownload() {
    appState.activeDownloadId = null;
    appState.isDownloading = false;
    resetProgressBar();
    showScreen(el.screenInput);
    try {
      await window.pywebview.api.cancel_download();
      showToast('Загрузка отменена', 'info');
    } catch (e) { /* ignore */ }
  }

  el.btnCancelDownload.addEventListener('click', cancelActiveDownload);
  if (el.btnCancelAutoClose) {
    el.btnCancelAutoClose.addEventListener('click', () => {
      cancelAutoCloseTimer();
      scheduleWindowHeightSync(false);
    });
  }
  el.btnCopyFile.addEventListener('click', async () => {
    const r = await window.pywebview.api.copy_file_to_clipboard(appState.lastFilepath);
    showToast(
      r && r.success ? 'Файл скопирован в буфер обмена' : ((r && r.error) || 'Не удалось скопировать файл'),
      r && r.success ? 'ok' : 'err'
    );
  });
  el.btnOpenFolder.addEventListener('click', () => window.pywebview.api.open_folder(appState.lastFilepath));
  el.btnOpenFile.addEventListener('click', () => window.pywebview.api.open_file(appState.lastFilepath));
  el.btnAgain.addEventListener('click', () => { el.urlInput.value = ''; showScreen(el.screenInput); });
  el.btnErrorBack.addEventListener('click', () => showScreen(el.screenInput));

  function showError(msg) {
    el.errorText.textContent = msg;
    showScreen(el.screenError);
  }

  // --------------------------------------------------------------------------
  // Settings Hub & Sub-screens
  // --------------------------------------------------------------------------
  async function loadSettingsHubState() {
    try {
      const s = await window.pywebview.api.get_settings_hub_state();
      el.hubDescPostprocess.textContent = s.postprocess || '';
      el.hubDescDownload.textContent = s.download || '';
      el.hubDescProxy.textContent = s.proxy || '';
      el.hubDescCookhook.textContent = s.cookhook || '';
      el.hubDescWinint.textContent = s.windows || '';
      if (el.hubDescUpdates) el.hubDescUpdates.textContent = s.updates || '';
    } catch (e) { /* ignore */ }
  }

  document.getElementById('menu-hub-postprocess').addEventListener('click', () => showScreen(el.screenSettingsPostprocess));
  document.getElementById('menu-hub-download').addEventListener('click', () => showScreen(el.screenSettingsDownload));
  document.getElementById('menu-hub-proxy').addEventListener('click', () => showScreen(el.screenSettingsProxy));
  document.getElementById('menu-hub-cookhook').addEventListener('click', () => showScreen(el.screenSettingsCookhook));
  document.getElementById('menu-hub-winint').addEventListener('click', () => showScreen(el.screenSettingsWinint));
  const menuHubUpdates = document.getElementById('menu-hub-updates');
  if (menuHubUpdates) menuHubUpdates.addEventListener('click', () => showScreen(el.screenSettingsUpdates));

  // Postprocess
  async function loadPostprocessState() {
    renderPostprocessUI(await window.pywebview.api.get_postprocess_state());
  }
  function renderPostprocessUI(s) {
    updateToggleBtn(el.btnPpEmbedThumb, s.embed_thumbnail);
    updateToggleBtn(el.btnPpCropCover, s.crop_music_cover);
    updateToggleBtn(el.btnPpEmbedMeta, s.embed_metadata);
    updateToggleBtn(el.btnPpDownloadSubs, s.download_subs);
    el.valPpSubLangs.textContent = s.sub_langs || 'ru, en';
  }
  async function togglePp(k) { renderPostprocessUI(await window.pywebview.api.toggle_postprocess_setting(k)); }
  document.getElementById('row-pp-embed-thumb').addEventListener('click', () => togglePp('embed_thumbnail'));
  document.getElementById('row-pp-crop-cover').addEventListener('click', () => togglePp('crop_music_cover'));
  document.getElementById('row-pp-embed-meta').addEventListener('click', () => togglePp('embed_metadata'));
  document.getElementById('row-pp-download-subs').addEventListener('click', () => togglePp('download_subs'));
  document.getElementById('row-pp-sub-langs').addEventListener('click', () => {
    showTuiPrompt('ЯЗЫКИ СУБТИТРОВ', 'Коды языков через запятую (например: ru, en):', el.valPpSubLangs.textContent, false, async (v) => {
      renderPostprocessUI(await window.pywebview.api.set_sub_langs(v));
    });
  });

  // Download Settings & Auto-Close Slider
  function initAutoCloseTicks() {
    if (!el.autoCloseTicks || el.autoCloseTicks.children.length > 0) return;
    for (let i = 0; i <= 31; i++) {
      const tick = document.createElement('span');
      if (i === 0 || i === 31) tick.className = 'slider-tick edge';
      else if (i % 5 === 0) tick.className = 'slider-tick major';
      else tick.className = 'slider-tick';
      el.autoCloseTicks.appendChild(tick);
    }
  }
  initAutoCloseTicks();

  function autoCloseModeToSlider(mode) {
    const m = String(mode || 'never').toLowerCase();
    if (m === 'immediate') return 0;
    if (m === 'never') return 31;
    const n = parseInt(m, 10);
    if (Number.isFinite(n) && n >= 1 && n <= 30) return n;
    return 31;
  }

  function sliderToAutoCloseMode(val) {
    const n = parseInt(val, 10);
    if (!Number.isFinite(n) || n >= 31) return 'never';
    if (n <= 0) return 'immediate';
    return String(n);
  }

  function formatAutoCloseLabel(mode) {
    const m = String(mode || 'never').toLowerCase();
    if (m === 'immediate') return 'Сразу';
    if (m === 'never') return 'Не закрывать';
    const n = parseInt(m, 10);
    return Number.isFinite(n) && n >= 1 ? `${n} сек` : 'Не закрывать';
  }

  function updateAutoCloseSliderUI(mode) {
    const cleanMode = sliderToAutoCloseMode(autoCloseModeToSlider(mode));
    if (el.sliderDlAutoClose) {
      el.sliderDlAutoClose.value = String(autoCloseModeToSlider(cleanMode));
    }
    if (el.valDlAutoClose) {
      el.valDlAutoClose.textContent = formatAutoCloseLabel(cleanMode);
      el.valDlAutoClose.className = cleanMode === 'never' ? 'slider-value dim-text' : 'slider-value cyan-text';
    }
  }

  // Filename Template Conversion & Variant 3 Editor
  const TMPL_TAG_MAP = [
    { human: '{Автор}', ytdlpAudio: '%(artist,uploader)s', ytdlpVideo: '%(artist,uploader)s', patterns: ['%(artist,uploader)s', '%(uploader,channel)s', '%(artist)s', '%(uploader)s', '%(channel)s'] },
    { human: '{Название}', ytdlpAudio: '%(title)s', ytdlpVideo: '%(title)s', patterns: ['%(title)s'] },
    { human: '{Альбом}', ytdlpAudio: '%(album)s', ytdlpVideo: '%(album)s', patterns: ['%(album)s'] },
    { human: '{Год}', ytdlpAudio: '%(release_year,upload_date>%Y)s', ytdlpVideo: '%(release_year,upload_date>%Y)s', patterns: ['%(release_year,upload_date>%Y)s', '%(release_year)s', '%(upload_date>%Y)s'] },
    { human: '{Дата}', ytdlpAudio: '%(upload_date>%Y-%m-%d)s', ytdlpVideo: '%(upload_date>%Y-%m-%d)s', patterns: ['%(upload_date>%Y-%m-%d)s', '%(upload_date)s'] },
    { human: '{Качество}', ytdlpAudio: '%(height)sp', ytdlpVideo: '%(height)sp', patterns: ['%(height)sp', '%(resolution)s'] },
    { human: '{Номер}', ytdlpAudio: '%(playlist_index&{:02d}|)s', ytdlpVideo: '%(playlist_index&{:02d}|)s', patterns: ['%(playlist_index&{:02d}|)s', '%(playlist_index)02d', '%(playlist_index)s'] },
    { human: '{ID}', ytdlpAudio: '%(id)s', ytdlpVideo: '%(id)s', patterns: ['%(id)s'] },
  ];

  const TMPL_SAMPLE_DATA = {
    audio: {
      '{Автор}': 'Daft Punk',
      '{Название}': 'Get Lucky',
      '{Альбом}': 'Random Access Memories',
      '{Год}': '2013',
      '{Дата}': '2013-05-17',
      '{Качество}': '160kbps',
      '{Номер}': '01',
      '{ID}': '5NV6Rdv1a3I',
    },
    video: {
      '{Автор}': 'Veritasium',
      '{Название}': 'Why Gravity is Not a Force',
      '{Альбом}': 'Science',
      '{Год}': '2026',
      '{Дата}': '2026-03-14',
      '{Качество}': '1080p',
      '{Номер}': '01',
      '{ID}': 'XRr1kaXKBsU',
    },
  };

  const TMPL_PRESETS = {
    audio: [
      { label: 'Автор - Название', human: '{Автор} - {Название}' },
      { label: 'Только название', human: '{Название}' },
      { label: 'Название (Автор)', human: '{Название} ({Автор})' },
      { label: 'Год - Автор - Название', human: '{Год} - {Автор} - {Название}' },
      { label: 'Альбом / Автор - Название', human: '{Альбом}/{Автор} - {Название}' },
    ],
    video: [
      { label: 'Автор - Название', human: '{Автор} - {Название}' },
      { label: 'Только название', human: '{Название}' },
      { label: 'Название [Качество]', human: '{Название} [{Качество}]' },
      { label: 'Дата - Автор - Название', human: '{Дата} - {Автор} - {Название}' },
      { label: 'Автор / Название', human: '{Автор}/{Название}' },
    ],
  };

  const TMPL_CHIPS = {
    audio: [
      { label: '+ Автор', token: '{Автор}' },
      { label: '+ Название', token: '{Название}' },
      { label: '+ Альбом', token: '{Альбом}' },
      { label: '+ Год', token: '{Год}' },
      { label: '+ Дата', token: '{Дата}' },
      { label: '+ Номер', token: '{Номер}' },
      { label: '+ ID', token: '{ID}' },
    ],
    video: [
      { label: '+ Автор', token: '{Автор}' },
      { label: '+ Название', token: '{Название}' },
      { label: '+ Качество', token: '{Качество}' },
      { label: '+ Год', token: '{Год}' },
      { label: '+ Дата', token: '{Дата}' },
      { label: '+ Номер', token: '{Номер}' },
      { label: '+ ID', token: '{ID}' },
    ],
  };

  function ytdlpToHumanTemplate(raw) {
    let s = String(raw || '').trim();
    s = s.replace(/\.%\(ext\)s$/i, '');
    for (const entry of TMPL_TAG_MAP) {
      for (const pat of entry.patterns) {
        if (s.includes(pat)) {
          s = s.split(pat).join(entry.human);
        }
      }
    }
    return s;
  }

  function humanToYtdlpTemplate(human, tmplType) {
    let s = String(human || '').trim();
    if (!s) return 'D';
    // Allow spaces around slash in UI (" / ") to map cleanly to folder separator "/"
    s = s.replace(/\s*\/\s*/g, '/');
    for (const entry of TMPL_TAG_MAP) {
      const target = tmplType === 'audio' ? entry.ytdlpAudio : entry.ytdlpVideo;
      if (s.includes(entry.human)) {
        s = s.split(entry.human).join(target);
      }
    }
    if (!/%\(ext\)s/i.test(s)) {
      s = `${s}.%(ext)s`;
    }
    return s;
  }

  function getTemplatePreviewExt(tmplType) {
    const cache = appState.downloadSettingsCache || {};
    if (tmplType === 'audio') {
      return (cache.default_audio_format || 'opus').toLowerCase();
    }
    return (cache.default_video_format || 'mp4').toLowerCase();
  }

  function renderHumanPreview(human, tmplType) {
    const ext = getTemplatePreviewExt(tmplType);
    const sample = TMPL_SAMPLE_DATA[tmplType] || TMPL_SAMPLE_DATA.audio;
    let out = String(human || '').trim();
    if (!out) out = '{Автор} - {Название}';
    out = out.replace(/\.%\(ext\)s$/i, '').replace(/\s*\/\s*/g, '/');
    for (const [tag, val] of Object.entries(sample)) {
      out = out.split(tag).join(val);
    }
    // Also preview raw yt-dlp tokens if user typed them manually
    out = ytdlpToHumanTemplate(out);
    for (const [tag, val] of Object.entries(sample)) {
      out = out.split(tag).join(val);
    }
    return `${out}.${ext}`;
  }

  function insertIntoTemplateInput(text, wrapPair = null) {
    const inp = el.tmplEditorInput;
    if (!inp) return;
    const start = inp.selectionStart ?? inp.value.length;
    const end = inp.selectionEnd ?? inp.value.length;
    const val = inp.value;
    if (wrapPair) {
      const openCh = wrapPair[0];
      const closeCh = wrapPair[1];
      const selected = val.slice(start, end);
      const inserted = selected ? `${openCh}${selected}${closeCh}` : `${openCh}${closeCh}`;
      inp.value = val.slice(0, start) + inserted + val.slice(end);
      const caret = selected ? start + inserted.length : start + 1;
      inp.focus();
      inp.setSelectionRange(caret, caret);
    } else {
      inp.value = val.slice(0, start) + text + val.slice(end);
      const caret = start + text.length;
      inp.focus();
      inp.setSelectionRange(caret, caret);
    }
    updateTemplateLivePreview();
  }

  function updateTemplateLivePreview() {
    const tmplType = appState.templateEditorType || 'audio';
    const curVal = el.tmplEditorInput ? el.tmplEditorInput.value : '';
    if (el.tmplEditorPreview) {
      el.tmplEditorPreview.textContent = renderHumanPreview(curVal, tmplType);
    }
    const normalized = curVal.trim().replace(/\s*\/\s*/g, '/');
    if (el.tmplPresetsList) {
      el.tmplPresetsList.querySelectorAll('.tmpl-preset-row').forEach((row) => {
        row.classList.toggle('active', row.getAttribute('data-human') === normalized);
      });
    }
  }

  function renderTemplateEditor() {
    const tmplType = appState.templateEditorType || 'audio';
    const cache = appState.downloadSettingsCache || {};
    const rawCurrent = tmplType === 'audio' ? cache.filename_template_audio : cache.filename_template_video;
    const ext = getTemplatePreviewExt(tmplType);

    if (el.tmplEditorTitle) {
      el.tmplEditorTitle.textContent = tmplType === 'audio' ? 'Шаблон имени аудио' : 'Шаблон имени видео';
    }
    if (el.tmplEditorExt) {
      el.tmplEditorExt.textContent = `.${ext}`;
    }
    if (el.tmplEditorInput) {
      el.tmplEditorInput.value = ytdlpToHumanTemplate(rawCurrent || '%(artist,uploader)s - %(title)s.%(ext)s');
    }

    if (el.tmplPresetsList) {
      el.tmplPresetsList.innerHTML = '';
      const presets = TMPL_PRESETS[tmplType] || TMPL_PRESETS.audio;
      presets.forEach((p, idx) => {
        const row = document.createElement('div');
        row.className = 'tmpl-preset-row';
        row.setAttribute('data-human', p.human);
        row.innerHTML = `<span class="tmpl-preset-label"><span class="cyan-text">[${idx + 1}]</span> ${p.label}</span><span class="tmpl-preset-example"></span>`;
        row.querySelector('.tmpl-preset-example').textContent = renderHumanPreview(p.human, tmplType);
        row.addEventListener('click', () => {
          if (el.tmplEditorInput) {
            el.tmplEditorInput.value = p.human;
            el.tmplEditorInput.focus();
          }
          updateTemplateLivePreview();
        });
        el.tmplPresetsList.appendChild(row);
      });
    }

    if (el.tmplTagButtons) {
      el.tmplTagButtons.innerHTML = '';
      const chips = TMPL_CHIPS[tmplType] || TMPL_CHIPS.audio;
      chips.forEach((c) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'tmpl-chip';
        btn.textContent = `[${c.label}]`;
        btn.addEventListener('click', () => insertIntoTemplateInput(c.token));
        el.tmplTagButtons.appendChild(btn);
      });
    }

    updateTemplateLivePreview();
  }

  async function saveTemplateEditor() {
    const tmplType = appState.templateEditorType || 'audio';
    const humanVal = el.tmplEditorInput ? el.tmplEditorInput.value : '';
    const ytdlpVal = humanToYtdlpTemplate(humanVal, tmplType);
    const updated = await window.pywebview.api.set_filename_template(tmplType, ytdlpVal);
    renderDownloadUI(updated);
    showToast('Шаблон имени сохранён', 'ok');
    showScreen(el.screenSettingsDownload);
  }

  async function loadDownloadSettingsState() {
    renderDownloadUI(await window.pywebview.api.get_download_settings_state());
  }
  function renderDownloadUI(s) {
    appState.downloadSettingsCache = s || {};
    el.valDlVideoFmt.textContent = (s.default_video_format || 'mp4').toUpperCase();
    el.valDlAudioCodec.textContent = (s.video_audio_codec || 'aac').toUpperCase();
    el.valDlAudioFmt.textContent = (s.default_audio_format || 'opus').toUpperCase();
    el.valDlMp3Quality.textContent = (s.mp3_quality || 'best').toUpperCase();
    updateToggleBtn(el.btnDlNoOverwrites, s.no_overwrites);
    el.valDlFragments.textContent = String(s.concurrent_fragments || 5);
    el.valDlTmplAudio.textContent = ytdlpToHumanTemplate(s.filename_template_audio || '');
    el.valDlTmplVideo.textContent = ytdlpToHumanTemplate(s.filename_template_video || '');
    updateToggleBtn(el.btnDlCopyClip, s.copy_to_clipboard_after_download);
    const acMode = String(s.auto_close_after_download || 'never');
    appState.config.auto_close_after_download = acMode;
    updateAutoCloseSliderUI(acMode);
  }
  document.getElementById('row-dl-video-fmt').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.cycle_video_format()));
  document.getElementById('row-dl-audio-codec').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.cycle_video_audio_codec()));
  document.getElementById('row-dl-audio-fmt').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.cycle_audio_format()));
  document.getElementById('row-dl-mp3-quality').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.cycle_mp3_quality()));
  document.getElementById('row-dl-no-overwrites').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.toggle_no_overwrites()));
  document.getElementById('row-dl-fragments').addEventListener('click', async () => renderDownloadUI(await window.pywebview.api.cycle_fragments()));
  document.getElementById('row-dl-tmpl-audio').addEventListener('click', () => {
    appState.templateEditorType = 'audio';
    showScreen(el.screenSettingsTemplate);
  });
  document.getElementById('row-dl-tmpl-video').addEventListener('click', () => {
    appState.templateEditorType = 'video';
    showScreen(el.screenSettingsTemplate);
  });
  document.getElementById('row-dl-copy-clip').addEventListener('click', async () => {
    renderDownloadUI(await window.pywebview.api.toggle_copy_to_clipboard_after_download());
  });
  if (el.sliderDlAutoClose) {
    el.sliderDlAutoClose.addEventListener('click', (e) => e.stopPropagation());
    el.sliderDlAutoClose.addEventListener('input', () => {
      const mode = sliderToAutoCloseMode(el.sliderDlAutoClose.value);
      appState.config.auto_close_after_download = mode;
      updateAutoCloseSliderUI(mode);
    });
    el.sliderDlAutoClose.addEventListener('change', async () => {
      const mode = sliderToAutoCloseMode(el.sliderDlAutoClose.value);
      renderDownloadUI(await window.pywebview.api.set_auto_close_after_download(mode));
    });
  }
  if (el.tmplEditorInput) {
    el.tmplEditorInput.addEventListener('input', updateTemplateLivePreview);
    el.tmplEditorInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        saveTemplateEditor();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        goBack();
      }
    });
  }
  document.querySelectorAll('#screen-settings-template [data-insert]').forEach((btn) => {
    btn.addEventListener('click', () => insertIntoTemplateInput(btn.getAttribute('data-insert')));
  });
  document.querySelectorAll('#screen-settings-template [data-wrap]').forEach((btn) => {
    btn.addEventListener('click', () => insertIntoTemplateInput('', btn.getAttribute('data-wrap')));
  });
  if (el.btnTmplSave) el.btnTmplSave.addEventListener('click', saveTemplateEditor);
  if (el.btnTmplDefault) {
    el.btnTmplDefault.addEventListener('click', () => {
      if (el.tmplEditorInput) {
        el.tmplEditorInput.value = '{Автор} - {Название}';
        el.tmplEditorInput.focus();
      }
      updateTemplateLivePreview();
    });
  }
  if (el.btnTmplClear) {
    el.btnTmplClear.addEventListener('click', () => {
      if (el.tmplEditorInput) {
        el.tmplEditorInput.value = '';
        el.tmplEditorInput.focus();
      }
      updateTemplateLivePreview();
    });
  }

  // Proxy Settings (Dual-Lane + Multi-Profile)
  async function loadProxyState() {
    renderProxyUI(await window.pywebview.api.get_proxy_state());
  }
  function renderProxyUI(s) {
    if (!s) return;
    appState.proxyStateCache = s;
    if (s.filter_presets) appState.proxyFilterPresets = s.filter_presets;

    const hasAnyNodes = s.has_any_nodes !== undefined ? s.has_any_nodes : s.has_nodes;
    if (!s.enabled) {
      el.proxyStatusProcess.textContent = '[Отключен]';
      el.proxyStatusProcess.className = 'dim-text';
    } else if (!hasAnyNodes) {
      el.proxyStatusProcess.textContent = '[NO NODES]';
      el.proxyStatusProcess.className = 'yellow-text';
    } else if (s.is_running) {
      el.proxyStatusProcess.textContent = s.has_nodes ? '[Активен]' : '[Только 10808]';
      el.proxyStatusProcess.className = s.has_nodes ? 'green-text' : 'yellow-text';
    } else {
      el.proxyStatusProcess.textContent = '[Остановлен]';
      el.proxyStatusProcess.className = 'dim-text';
    }

    const shortName = (raw, maxLen = 22) => {
      const txt = String(raw || 'Основной');
      return txt.length > maxLen ? `${txt.slice(0, maxLen - 1)}…` : txt;
    };
    if (el.btnPxOpenProfiles) {
      el.btnPxOpenProfiles.textContent = `[${shortName(s.active_profile_name, 22)}]`;
      el.btnPxOpenProfiles.title = `Профиль: ${s.active_profile_name || 'Основной'} — нажмите для управления [P]`;
    }

    if (s.has_nodes) {
      const spSuffix = s.node_speed_label ? ` │ ${s.node_speed_label}` : '';
      el.proxyStatusNode.textContent = `${s.country} (${s.node_tag || '-'})${spSuffix}`;
    } else {
      el.proxyStatusNode.textContent = 'NO NODES';
    }

    const totalW = Number(s.working_nodes || 0);
    const healthyW = s.healthy_nodes != null ? Number(s.healthy_nodes) : totalW;
    el.proxyStatusPool.textContent = totalW > 0 ? `${totalW} (здоровых: ${healthyW})` : '0';
    el.proxyStatusSub.textContent = s.sub_display || s.subscription_url || '';
    updateToggleBtn(el.btnPxToggle, s.enabled);

    const d = s.direct || {};
    el.btnDirectYt.textContent = `[YT: ${d.youtube ? 'ВКЛ' : 'ВЫКЛ'}]`;
    el.btnDirectYt.className = `bracket-btn ${d.youtube ? 'green' : 'dim-text'}`;
    el.btnDirectYtm.textContent = `[YTM: ${d.youtube_music ? 'ВКЛ' : 'ВЫКЛ'}]`;
    el.btnDirectYtm.className = `bracket-btn ${d.youtube_music ? 'green' : 'dim-text'}`;

    el.valPxLastSync.textContent = s.last_synced_at || 'Не обновлялась';
    const isManualSync = Boolean(s.is_syncing && s.sync_mode !== 'background');
    const isBgSync = Boolean(s.is_syncing && s.sync_mode === 'background');
    if (isBgSync) {
      el.proxySyncIndicator.textContent = '[~] Тихое фоновое обновление профиля (порты активны)...';
      el.proxySyncIndicator.className = 'sync-banner dim-text';
      el.rowPxCancelSync.classList.add('hidden');
    } else if (isManualSync) {
      el.proxySyncIndicator.className = 'sync-banner yellow-text';
      el.rowPxCancelSync.classList.remove('hidden');
    } else {
      el.proxySyncIndicator.classList.add('hidden');
      el.rowPxCancelSync.classList.add('hidden');
    }

    const spEnabled = !!s.shared_port_enabled;
    const spPort = s.shared_port || 10808;
    const spActive = !!s.shared_port_active;
    updateToggleBtn(el.btnPxSharedToggle, spEnabled);
    el.btnPxSharedPort.textContent = `[Порт: ${spPort}]`;

    if (spActive) {
      const shC = s.shared_country || '?';
      const ytmTag = s.shared_ytm_verified ? ' YTM OK' : '';
      const profTag = (s.shared_profile_id && s.effective_shared_profile_name)
        ? ` [${s.effective_shared_profile_name}]`
        : '';
      el.proxyStatusShared.textContent = `127.0.0.1:${spPort} │ ${shC}${ytmTag}${profTag}`;
      el.proxyStatusShared.className = 'green-text';
    } else if (spEnabled) {
      el.proxyStatusShared.textContent = `127.0.0.1:${spPort} [Ожидает прокси]`;
      el.proxyStatusShared.className = 'yellow-text';
    } else {
      el.proxyStatusShared.textContent = '[Выключен]';
      el.proxyStatusShared.className = 'dim-text';
    }
    if (el.btnRotateShared) el.btnRotateShared.classList.toggle('hidden', !spActive);
    el.btnCopySharedHttp.classList.toggle('hidden', !spEnabled);
    el.btnCopySharedSocks.classList.toggle('hidden', !spEnabled);

    if (el.valPxFiltersSummary) {
      const f = s.filters || {};
      const lat = Number(f.max_latency_ms || 1500);
      const deepNames = [];
      if (f.check_ytm_next) deepNames.push('next');
      if (f.check_ytm_song) deepNames.push('song');
      if (f.check_ytm_videoplayback) deepNames.push('playback');
      if (f.check_ytm_region) deepNames.push('region');
      if (f.check_ytm_browse) deepNames.push('browse');
      if (deepNames.length > 0) {
        el.valPxFiltersSummary.textContent = `${lat}ms │ + ${deepNames.join(', ')}`;
        el.valPxFiltersSummary.className = 'cyan-text';
      } else {
        el.valPxFiltersSummary.textContent = `Базовые (${lat}ms)`;
        el.valPxFiltersSummary.className = 'dim-text';
      }
    }

    if (el.valPxProfilesSummary) {
      const profs = Array.isArray(s.profiles) ? s.profiles : [];
      const count = profs.length || 1;
      const shNote = (s.shared_profile_id && s.effective_shared_profile_name)
        ? ` │ 10808: ${shortName(s.effective_shared_profile_name, 16)}`
        : '';
      el.valPxProfilesSummary.textContent = `${shortName(s.active_profile_name, 22)} (${count})${shNote}`;
      el.valPxProfilesSummary.title = s.active_profile_name || 'Основной';
    }
  }

  function startPingPolling() {
    triggerPingCheck();
    if (!appState.pingInterval) appState.pingInterval = setInterval(triggerPingCheck, 8000);
  }
  async function triggerPingCheck() {
    if (appState.pingInFlight) return;
    appState.pingInFlight = true;
    try {
      const p = await window.pywebview.api.measure_pings();
      const fmt = (v) => (v == null ? '<span class="dim-text">—</span>' : `<span class="${v < 300 ? 'green-text' : v < 600 ? 'yellow-text' : 'red-text'}">${v}ms</span>`);
      const parts = [`Node: ${fmt(p.node)}`, `YT: ${fmt(p.yt)}`, `YTM: ${fmt(p.ytm)}`];
      if (appState.proxyStateCache && appState.proxyStateCache.shared_port_active && p.shared_ytm != null) {
        parts.push(`10808: ${fmt(p.shared_ytm)}`);
      }
      el.proxyPingsDisplay.innerHTML = parts.join(' │ ');
    } catch (e) { /* ignore */ }
    finally {
      appState.pingInFlight = false;
    }
  }

  if (el.btnPxOpenProfiles) {
    el.btnPxOpenProfiles.addEventListener('click', (e) => {
      e.stopPropagation();
      showScreen(el.screenSettingsProxyProfiles);
    });
  }
  const rowPxProfiles = document.getElementById('row-px-profiles');
  if (rowPxProfiles) rowPxProfiles.addEventListener('click', () => showScreen(el.screenSettingsProxyProfiles));

  document.getElementById('row-px-toggle').addEventListener('click', async () => renderProxyUI(await window.pywebview.api.toggle_proxy()));
  document.getElementById('row-px-rotate').addEventListener('click', async () => {
    const r = await window.pywebview.api.rotate_node('download');
    if (r.state) renderProxyUI(r.state);
    triggerPingCheck();
  });
  if (el.btnRotateShared) {
    el.btnRotateShared.addEventListener('click', async (e) => {
      e.stopPropagation();
      const r = await window.pywebview.api.rotate_node('shared');
      if (r && r.state) renderProxyUI(r.state);
      if (r && r.country) showToast(`Порт 10808 переключен: ${r.country}`, 'ok');
      triggerPingCheck();
    });
  }
  document.getElementById('row-px-region').addEventListener('click', async () => {
    const r = await window.pywebview.api.cycle_region('download');
    if (r.state) renderProxyUI(r.state);
    triggerPingCheck();
  });
  document.getElementById('row-px-source').addEventListener('click', async () => {
    const cur = await window.pywebview.api.get_proxy_state();
    showTuiPrompt('URL ПОДПИСКИ ПРОКСИ', 'Введите ссылку на Clash YAML / Base64 подписку:', cur.subscription_url || '', false, async (v) => {
      if (!v) return;
      const r = await window.pywebview.api.set_proxy_source('url', v);
      if (r.state) renderProxyUI(r.state);
      showToast('URL подписки сохранен', 'ok');
    });
  });
  el.btnDirectYt.addEventListener('click', async (e) => {
    e.stopPropagation();
    renderProxyUI(await window.pywebview.api.toggle_direct_service('youtube'));
  });
  el.btnDirectYtm.addEventListener('click', async (e) => {
    e.stopPropagation();
    renderProxyUI(await window.pywebview.api.toggle_direct_service('youtube_music'));
  });

  async function triggerManualProxySync(profileId = null, profileName = '') {
    appState.syncingProfileLabel = profileName || '';
    const pTag = appState.syncingProfileLabel ? `«${appState.syncingProfileLabel}» · ` : '';
    el.proxySyncIndicator.textContent = `[~] ${pTag}Запуск обновления пула прокси (без обрыва портов)...`;
    el.proxySyncIndicator.className = 'sync-banner yellow-text';
    el.rowPxCancelSync.classList.remove('hidden');
    const r = await window.pywebview.api.start_proxy_sync(profileId);
    if (!r || !r.success) {
      appState.syncingProfileLabel = '';
      el.proxySyncIndicator.classList.add('hidden');
      el.rowPxCancelSync.classList.add('hidden');
      showToast((r && r.error) || 'Ошибка запуска синхронизации', 'err');
    }
  }

  document.getElementById('row-px-sync').addEventListener('click', () => triggerManualProxySync(null, ''));
  document.getElementById('row-px-cancel-sync').addEventListener('click', async () => {
    const r = await window.pywebview.api.cancel_proxy_sync();
    if (r.state) renderProxyUI(r.state);
    showToast('Синхронизация отменена', 'info');
  });
  document.getElementById('row-px-custom').addEventListener('click', () => {
    appState.editingCustomProfileId = null;
    appState.editingCustomProfileName = (appState.proxyStateCache && appState.proxyStateCache.active_profile_name) || '';
    showScreen(el.screenSettingsCustomProxies);
  });
  const rowPxFilters = document.getElementById('row-px-filters');
  if (rowPxFilters) rowPxFilters.addEventListener('click', () => {
    appState.editingFiltersProfileId = null;
    appState.editingFiltersProfileName = (appState.proxyStateCache && appState.proxyStateCache.active_profile_name) || '';
    showScreen(el.screenSettingsProxyFilters);
  });
  document.getElementById('row-px-shared').addEventListener('click', async () => {
    const r = await window.pywebview.api.toggle_shared_proxy_port();
    if (r.state) renderProxyUI(r.state);
    if (!r.success && r.error) {
      showToast(r.error, 'err');
    } else if (r.state) {
      const msg = r.state.shared_port_enabled
        ? `Общий порт 127.0.0.1:${r.state.shared_port} включен`
        : 'Общий системный порт выключен';
      showToast(msg, 'ok');
    }
  });
  el.btnPxSharedPort.addEventListener('click', async (e) => {
    e.stopPropagation();
    const cur = await window.pywebview.api.get_proxy_state();
    const curPort = String((cur && cur.shared_port) || 10808);
    showTuiPrompt(
      'ОБЩИЙ СИСТЕМНЫЙ ПОРТ (HTTP / SOCKS5)',
      'Введите номер порта 1024-65535 (по умолчанию 10808):',
      curPort,
      true,
      async (v) => {
        if (!v) return;
        const r = await window.pywebview.api.set_shared_proxy_port(v);
        if (r.state) renderProxyUI(r.state);
        showToast(
          r.success ? `Порт установлен: 127.0.0.1:${r.state.shared_port}` : (r.error || 'Недопустимый порт'),
          r.success ? 'ok' : 'err'
        );
      }
    );
  });
  el.btnCopySharedHttp.addEventListener('click', async (e) => {
    e.stopPropagation();
    const r = await window.pywebview.api.copy_shared_proxy_address('http');
    showToast(r.success ? `Скопировано: ${r.address}` : 'Не удалось скопировать', r.success ? 'ok' : 'err');
  });
  el.btnCopySharedSocks.addEventListener('click', async (e) => {
    e.stopPropagation();
    const r = await window.pywebview.api.copy_shared_proxy_address('socks5');
    showToast(r.success ? `Скопировано: ${r.address}` : 'Не удалось скопировать', r.success ? 'ok' : 'err');
  });

  window.onProxySyncProgress = function (d) {
    el.proxySyncIndicator.className = 'sync-banner yellow-text';
    const pTag = appState.syncingProfileLabel ? `«${appState.syncingProfileLabel}» · ` : '';
    if (d.stage === 'fetching') {
      el.proxySyncIndicator.textContent = `[~] ${pTag}Загрузка подписки...`;
    } else if (d.stage === 'tcp') {
      el.proxySyncIndicator.textContent = `[~] ${pTag}TCP пре-фильтр: [${d.current}/${d.total}], живых: ${d.working}`;
    } else if (d.stage === 'filters') {
      el.proxySyncIndicator.textContent = `[~] ${pTag}GeoIP и фильтры YTM: [${d.current}/${d.total}]`;
    } else if (d.stage === 'egress') {
      el.proxySyncIndicator.textContent = `[~] ${pTag}Проверка стран выхода (GeoIP): [${d.current}/${d.total}]`;
    } else if (d.stage === 'speed') {
      el.proxySyncIndicator.textContent = `[~] ${pTag}Замер скорости CDN (МБ/с): [${d.current}/${d.total}]`;
    } else {
      el.proxySyncIndicator.textContent = `[~] ${pTag}Пинг YT/YTM: [${d.current}/${d.total}], рабочих: ${d.working}`;
    }
  };
  window.onProxySyncComplete = function (res, state) {
    appState.syncingProfileLabel = '';
    el.proxySyncIndicator.classList.add('hidden');
    el.rowPxCancelSync.classList.add('hidden');
    if (state) {
      renderProxyUI(state);
      if (getActiveScreen() === el.screenSettingsProxyProfiles) {
        renderProxyProfilesUI(state);
      }
    }
    if (res && res.success) {
      const filtNote = res.filtered_out ? `, отсеяно: ${res.filtered_out}` : '';
      const spdNote = res.best_speed_kbps
        ? (res.best_speed_kbps >= 1024 ? `, топ: ${(res.best_speed_kbps / 1024).toFixed(1)} МБ/с` : `, топ: ${res.best_speed_kbps} КБ/с`)
        : '';
      const secNote = res.elapsed_ms ? ` за ${(res.elapsed_ms / 1000).toFixed(1)}с` : '';
      showToast(`Рабочих нод: ${res.working}${filtNote}${spdNote}${secNote}`, 'ok', 4800);
    } else if (res && res.error) {
      showToast(res.error, 'err', 4500);
    }
    triggerPingCheck();
  };

  // Proxy Node Selection Filters Screen
  const PXF_FALLBACK_PRESETS = {
    base: {
      check_yt_ping: true,
      check_ytm_ping: true,
      exclude_host_country: true,
      max_latency_ms: 1500,
      measure_speed: true,
      check_ytm_next: false,
      check_ytm_song: false,
      check_ytm_videoplayback: false,
      check_ytm_region: false,
      check_ytm_browse: false,
    },
    ytm403: {
      check_yt_ping: true,
      check_ytm_ping: true,
      exclude_host_country: true,
      max_latency_ms: 1500,
      measure_speed: true,
      check_ytm_next: true,
      check_ytm_song: false,
      check_ytm_videoplayback: true,
      check_ytm_region: true,
      check_ytm_browse: true,
    },
    strict: {
      check_yt_ping: true,
      check_ytm_ping: true,
      exclude_host_country: true,
      max_latency_ms: 1500,
      measure_speed: true,
      check_ytm_next: true,
      check_ytm_song: true,
      check_ytm_videoplayback: true,
      check_ytm_region: true,
      check_ytm_browse: true,
    },
  };

  const PXF_PROBE_KEYS = [
    'check_yt_ping',
    'check_ytm_ping',
    'exclude_host_country',
    'measure_speed',
    'check_ytm_next',
    'check_ytm_song',
    'check_ytm_videoplayback',
    'check_ytm_region',
    'check_ytm_browse',
  ];

  let pxfIsTesting = false;

  function clearProxyFilterBadges() {
    for (const key of PXF_PROBE_KEYS) {
      const b = document.getElementById(`pxf-res-${key}`);
      if (b) {
        b.textContent = '';
        b.className = 'filter-probe-badge hidden';
      }
    }
  }

  function renderProxyFiltersUI(filters, pxState) {
    const f = filters || {};
    updateToggleBtn(el.btnPxfYtPing, !!f.check_yt_ping);
    updateToggleBtn(el.btnPxfYtmPing, !!f.check_ytm_ping);
    updateToggleBtn(el.btnPxfExcludeHost, !!f.exclude_host_country);
    if (el.btnPxfMeasureSpeed) updateToggleBtn(el.btnPxfMeasureSpeed, f.measure_speed !== false);
    if (el.valPxfMaxLatency) {
      el.valPxfMaxLatency.textContent = `${Number(f.max_latency_ms || 1500)} ms`;
    }
    updateToggleBtn(el.btnPxfYtmNext, !!f.check_ytm_next);
    updateToggleBtn(el.btnPxfYtmSong, !!f.check_ytm_song);
    updateToggleBtn(el.btnPxfYtmVideoplayback, !!f.check_ytm_videoplayback);
    updateToggleBtn(el.btnPxfYtmRegion, !!f.check_ytm_region);
    updateToggleBtn(el.btnPxfYtmBrowse, !!f.check_ytm_browse);

    if (pxState && el.pxfActiveNode) {
      const targetProfName = appState.editingFiltersProfileName || pxState.active_profile_name || 'Основной';
      const isEditingNonActive = Boolean(
        appState.editingFiltersProfileId && appState.editingFiltersProfileId !== pxState.active_profile_id
      );
      if (isEditingNonActive) {
        el.pxfActiveNode.textContent = `[${targetProfName}] (настройка фильтров профиля)`;
        el.pxfActiveNode.className = 'cyan-text';
      } else if (pxState.is_running && pxState.has_nodes) {
        el.pxfActiveNode.textContent = `[${targetProfName}] ${pxState.country || '?'} (${pxState.node_tag || '-'})`;
        el.pxfActiveNode.className = 'green-text';
      } else {
        el.pxfActiveNode.textContent = `[${targetProfName}] ${pxState.has_nodes ? 'Остановлен' : 'Нет рабочих нод'}`;
        el.pxfActiveNode.className = 'dim-text';
      }
      if (el.btnPxfTestShared) {
        el.btnPxfTestShared.classList.toggle('hidden', !pxState.shared_port_active);
      }
    }

    const presets = appState.proxyFilterPresets || PXF_FALLBACK_PRESETS;
    const matchPreset = (preset) => preset && Object.keys(preset).every((k) => {
      if (k === 'max_latency_ms' || k === 'measure_speed') return true;
      return Boolean(f[k]) === Boolean(preset[k]);
    });
    if (el.btnPxfPresetBase) el.btnPxfPresetBase.classList.toggle('active', matchPreset(presets.base));
    if (el.btnPxfPresetYtm403) el.btnPxfPresetYtm403.classList.toggle('active', matchPreset(presets.ytm403));
    if (el.btnPxfPresetStrict) el.btnPxfPresetStrict.classList.toggle('active', matchPreset(presets.strict));
  }

  async function loadProxyFiltersState() {
    clearProxyFilterBadges();
    try {
      const pid = appState.editingFiltersProfileId || null;
      const r = await window.pywebview.api.get_proxy_filters(pid);
      if (r) {
        if (r.presets) appState.proxyFilterPresets = r.presets;
        renderProxyFiltersUI(r.filters, r.state);
        if (r.state) renderProxyUI(r.state);
      }
    } catch (_) { /* ignore */ }
  }

  async function toggleProxyFilterKey(key) {
    const pid = appState.editingFiltersProfileId || null;
    const r = await window.pywebview.api.toggle_proxy_filter(key, pid);
    if (r) {
      renderProxyFiltersUI(r.filters, r.state);
      if (r.state) renderProxyUI(r.state);
      if (!r.success && r.error) showToast(r.error, 'err');
    }
  }

  async function applyProxyFilterPreset(presetKey, label) {
    const pid = appState.editingFiltersProfileId || null;
    const r = await window.pywebview.api.apply_proxy_filter_preset(presetKey, pid);
    if (r) {
      renderProxyFiltersUI(r.filters, r.state);
      if (r.state) renderProxyUI(r.state);
      showToast(`Пресет фильтров: ${label}`, r.success ? 'ok' : 'err');
    }
  }

  async function runCurrentNodeFilterTest(lane = 'download') {
    if (pxfIsTesting) return;
    pxfIsTesting = true;
    for (const key of PXF_PROBE_KEYS) {
      const b = document.getElementById(`pxf-res-${key}`);
      if (b) {
        b.textContent = '...';
        b.className = 'filter-probe-badge pending';
      }
    }
    try {
      const r = await window.pywebview.api.test_current_node_filters(lane);
      if (!r || !r.success) {
        clearProxyFilterBadges();
        showToast((r && r.error) || 'Не удалось проверить текущую ноду', 'err');
        return;
      }
      const resMap = r.results || {};
      let okCount = 0;
      let totalCount = 0;
      for (const key of PXF_PROBE_KEYS) {
        const item = resMap[key];
        const b = document.getElementById(`pxf-res-${key}`);
        if (!b || !item) continue;
        totalCount += 1;
        if (item.ok) {
          okCount += 1;
          const label = ((key === 'exclude_host_country' || key === 'measure_speed') && item.reason)
            ? `${item.reason}`
            : `OK ${item.ms || 0}ms`;
          b.textContent = label;
          b.className = 'filter-probe-badge ok';
        } else {
          b.textContent = item.reason || (item.status ? `HTTP ${item.status}` : 'FAIL');
          b.className = 'filter-probe-badge fail';
        }
      }
      const laneTag = lane === 'shared' ? ' [10808]' : ' [12211]';
      showToast(`Проверка${laneTag} ${r.country || ''} (${r.node_tag || ''}): ${okCount}/${totalCount} пройдено`, okCount === totalCount ? 'ok' : 'info', 4200);
    } catch (_) {
      clearProxyFilterBadges();
      showToast('Ошибка проверки текущей ноды', 'err');
    } finally {
      pxfIsTesting = false;
    }
  }

  const pxfRowBindings = [
    ['row-pxf-yt-ping', 'check_yt_ping'],
    ['row-pxf-ytm-ping', 'check_ytm_ping'],
    ['row-pxf-exclude-host', 'exclude_host_country'],
    ['row-pxf-measure-speed', 'measure_speed'],
    ['row-pxf-ytm-next', 'check_ytm_next'],
    ['row-pxf-ytm-song', 'check_ytm_song'],
    ['row-pxf-ytm-videoplayback', 'check_ytm_videoplayback'],
    ['row-pxf-ytm-region', 'check_ytm_region'],
    ['row-pxf-ytm-browse', 'check_ytm_browse'],
  ];
  for (const [rowId, key] of pxfRowBindings) {
    const rowEl = document.getElementById(rowId);
    if (rowEl) rowEl.addEventListener('click', () => toggleProxyFilterKey(key));
  }
  const rowPxfMaxLat = document.getElementById('row-pxf-max-latency');
  if (rowPxfMaxLat) {
    rowPxfMaxLat.addEventListener('click', async () => {
      const r = await window.pywebview.api.cycle_proxy_max_latency(appState.editingFiltersProfileId || null);
      if (r) {
        renderProxyFiltersUI(r.filters, r.state);
        if (r.state) renderProxyUI(r.state);
      }
    });
  }
  if (el.btnPxfPresetBase) el.btnPxfPresetBase.addEventListener('click', () => applyProxyFilterPreset('base', 'Базовый'));
  if (el.btnPxfPresetYtm403) el.btnPxfPresetYtm403.addEventListener('click', () => applyProxyFilterPreset('ytm403', 'YTM + 403'));
  if (el.btnPxfPresetStrict) el.btnPxfPresetStrict.addEventListener('click', () => applyProxyFilterPreset('strict', 'Строгий'));
  if (el.btnPxfTest) el.btnPxfTest.addEventListener('click', () => runCurrentNodeFilterTest('download'));
  if (el.btnPxfTestShared) el.btnPxfTestShared.addEventListener('click', () => runCurrentNodeFilterTest('shared'));
  if (el.btnPxfSync) {
    el.btnPxfSync.addEventListener('click', () => {
      const pid = appState.editingFiltersProfileId || null;
      const pname = appState.editingFiltersProfileName || '';
      showScreen(el.screenSettingsProxy);
      setTimeout(() => triggerManualProxySync(pid, pname), 60);
    });
  }
  if (el.btnPxfReset) {
    el.btnPxfReset.addEventListener('click', async () => {
      const r = await window.pywebview.api.reset_proxy_filters(appState.editingFiltersProfileId || null);
      if (r) {
        clearProxyFilterBadges();
        renderProxyFiltersUI(r.filters, r.state);
        if (r.state) renderProxyUI(r.state);
        showToast('Фильтры сброшены по умолчанию', 'info');
      }
    });
  }

  // Proxy Profiles Manager Screen (Multi-Profile + Dual-Lane Role Binding)
  const PROFILE_BG_CYCLE = [30, 45, 60, 120, 0];

  async function loadProxyProfilesState() {
    try {
      const r = await window.pywebview.api.list_proxy_profiles();
      if (r && r.state) {
        renderProxyUI(r.state);
        renderProxyProfilesUI(r.state);
      }
    } catch (_) { /* ignore */ }
  }

  function formatProfileSpeed(kbps) {
    if (!kbps || kbps <= 0) return '';
    return kbps >= 1024 ? `${(kbps / 1024).toFixed(1)} МБ/с` : `${kbps} КБ/с`;
  }

  function renderProxyProfilesUI(state) {
    if (!state || !el.proxyProfilesList) return;
    const profiles = Array.isArray(state.profiles) ? state.profiles : [];
    if (el.pxpActiveLabel) {
      el.pxpActiveLabel.textContent = `${state.active_profile_name || 'Основной'} (${state.country || 'OFF'})`;
    }
    const dedicatedShared = Boolean(state.shared_profile_id);
    if (el.pxpSharedLabel) {
      el.pxpSharedLabel.textContent = dedicatedShared
        ? `${state.effective_shared_profile_name || '?'} (выделенный, ${state.shared_country || 'OFF'})`
        : `${state.active_profile_name || 'Основной'} (как активный, отд. нода: ${state.shared_country || 'OFF'})`;
    }
    if (el.btnPxpSharedSame) {
      el.btnPxpSharedSame.classList.toggle('hidden', !dedicatedShared);
    }

    el.proxyProfilesList.innerHTML = '';
    if (profiles.length === 0) {
      el.proxyProfilesList.innerHTML = '<div class="dim-text" style="padding:10px;">Профили не найдены.</div>';
      scheduleWindowHeightSync(false);
      return;
    }

    profiles.forEach((p, idx) => {
      const item = document.createElement('div');
      item.className = 'profile-item' + (p.is_active ? ' active-dl' : '');

      const top = document.createElement('div');
      top.className = 'profile-item-top';

      const nameWrap = document.createElement('div');
      nameWrap.className = 'profile-item-name-wrap';

      const numEl = document.createElement('span');
      numEl.className = 'cyan-text';
      numEl.textContent = `[${idx + 1}]`;
      nameWrap.appendChild(numEl);

      const nameEl = document.createElement('span');
      nameEl.className = 'profile-item-name';
      nameEl.textContent = p.name || p.id;
      nameWrap.appendChild(nameEl);

      if (p.is_active) {
        const bDl = document.createElement('span');
        bDl.className = 'profile-badge dl';
        bDl.textContent = '12211';
        nameWrap.appendChild(bDl);
      }
      if (p.is_shared) {
        const bSh = document.createElement('span');
        bSh.className = 'profile-badge sh';
        bSh.textContent = dedicatedShared ? '10808' : '10808*';
        nameWrap.appendChild(bSh);
      }
      const bBg = document.createElement('span');
      bBg.className = 'profile-badge bg';
      bBg.textContent = p.auto_refresh ? `Фон:${p.refresh_interval_min || 45}м` : 'Фон:ВЫКЛ';
      nameWrap.appendChild(bBg);

      if (p.is_syncing) {
        const bSync = document.createElement('span');
        bSync.className = 'profile-badge sync';
        bSync.textContent = 'SYNC';
        nameWrap.appendChild(bSync);
      }

      const statsEl = document.createElement('span');
      statsEl.className = 'profile-item-stats';
      const stParts = [`${p.working_nodes || 0} нод`];
      const spStr = formatProfileSpeed(p.best_speed_kbps);
      if (spStr) stParts.push(spStr);
      if (p.last_synced_at && p.last_synced_at !== 'Не обновлялась') stParts.push(p.last_synced_at);
      statsEl.textContent = stParts.join(' │ ');

      top.appendChild(nameWrap);
      top.appendChild(statsEl);

      const bottom = document.createElement('div');
      bottom.className = 'profile-item-bottom';

      const meta = document.createElement('span');
      meta.className = 'profile-item-meta';
      meta.textContent = p.source_type === 'custom'
        ? 'Свой список (в реестре)'
        : (p.subscription_url || 'URL подписки');
      meta.title = p.subscription_url || '';

      const actions = document.createElement('div');
      actions.className = 'profile-item-actions';

      if (!p.is_active) {
        const btnAct = document.createElement('button');
        btnAct.type = 'button';
        btnAct.className = 'bracket-btn cyan';
        btnAct.textContent = '[12211]';
        btnAct.title = 'Выбрать активным профилем для загрузок (12211)';
        btnAct.addEventListener('click', async () => {
          const r = await window.pywebview.api.set_active_proxy_profile(p.id);
          if (r && r.state) {
            renderProxyUI(r.state);
            renderProxyProfilesUI(r.state);
          }
          showToast(r && r.success ? `Активный профиль: ${p.name}` : ((r && r.error) || 'Ошибка'), r && r.success ? 'ok' : 'err');
        });
        actions.appendChild(btnAct);
      }

      const isPinnedDedicated = dedicatedShared && state.shared_profile_id === p.id;
      const btnSh = document.createElement('button');
      btnSh.type = 'button';
      btnSh.className = isPinnedDedicated ? 'bracket-btn yellow' : 'bracket-btn green';
      btnSh.textContent = isPinnedDedicated ? '[Откр.10808]' : '[10808]';
      btnSh.title = isPinnedDedicated
        ? 'Открепить от порта 10808 (следовать за активным профилем)'
        : 'Закрепить этот профиль за портом 10808 (YouTube Music)';
      btnSh.addEventListener('click', async () => {
        const target = isPinnedDedicated ? '' : p.id;
        const r = await window.pywebview.api.set_shared_proxy_profile(target);
        if (r && r.state) {
          renderProxyUI(r.state);
          renderProxyProfilesUI(r.state);
        }
        showToast(
          r && r.success
            ? (target ? `Порт 10808 закреплен за «${p.name}»` : 'Порт 10808 следует за активным профилем')
            : ((r && r.error) || 'Ошибка'),
          r && r.success ? 'ok' : 'err'
        );
      });
      actions.appendChild(btnSh);

      const btnSync = document.createElement('button');
      btnSync.type = 'button';
      btnSync.className = 'bracket-btn';
      btnSync.textContent = '[Обн.]';
      btnSync.title = 'Быстро обновить пул этого профиля';
      btnSync.addEventListener('click', () => {
        showScreen(el.screenSettingsProxy);
        setTimeout(() => triggerManualProxySync(p.id, p.name || ''), 60);
      });
      actions.appendChild(btnSync);

      const btnEditSrc = document.createElement('button');
      btnEditSrc.type = 'button';
      btnEditSrc.className = 'bracket-btn dim-text';
      btnEditSrc.textContent = p.source_type === 'custom' ? '[Список]' : '[URL]';
      btnEditSrc.title = p.source_type === 'custom'
        ? 'Редактировать свой список прокси этого профиля'
        : 'Изменить URL подписки этого профиля';
      btnEditSrc.addEventListener('click', () => {
        if (p.source_type === 'custom') {
          appState.editingCustomProfileId = p.id;
          appState.editingCustomProfileName = p.name || '';
          openQuickScreen(el.screenSettingsCustomProxies);
        } else {
          showTuiPrompt(
            `URL ПОДПИСКИ — ${p.name || p.id}`,
            'Введите ссылку на Clash YAML / Base64 подписку:',
            p.subscription_url || '',
            false,
            async (v) => {
              if (!v) return;
              const r = await window.pywebview.api.update_proxy_profile(p.id, null, 'url', v, null, null);
              if (r && r.state) {
                renderProxyUI(r.state);
                renderProxyProfilesUI(r.state);
              }
              showToast(r && r.success ? `URL обновлён для «${p.name}»` : ((r && r.error) || 'Ошибка'), r && r.success ? 'ok' : 'err');
            }
          );
        }
      });
      actions.appendChild(btnEditSrc);

      const btnFilt = document.createElement('button');
      btnFilt.type = 'button';
      btnFilt.className = 'bracket-btn dim-text';
      btnFilt.textContent = '[Фильтры]';
      btnFilt.title = 'Настроить фильтры отбора нод для этого профиля';
      btnFilt.addEventListener('click', () => {
        appState.editingFiltersProfileId = p.id;
        appState.editingFiltersProfileName = p.name || '';
        openQuickScreen(el.screenSettingsProxyFilters);
      });
      actions.appendChild(btnFilt);

      const btnBg = document.createElement('button');
      btnBg.type = 'button';
      btnBg.className = 'bracket-btn dim-text';
      btnBg.textContent = '[Фон]';
      btnBg.title = 'Переключить интервал тихого фонового обновления (30/45/60/120м/ВЫКЛ)';
      btnBg.addEventListener('click', async () => {
        const curVal = p.auto_refresh ? Number(p.refresh_interval_min || 45) : 0;
        const i = PROFILE_BG_CYCLE.indexOf(curVal);
        const nxt = PROFILE_BG_CYCLE[(i + 1) % PROFILE_BG_CYCLE.length];
        const r = await window.pywebview.api.update_proxy_profile(
          p.id,
          null,
          null,
          null,
          nxt > 0,
          nxt > 0 ? nxt : (p.refresh_interval_min || 45)
        );
        if (r && r.state) {
          renderProxyUI(r.state);
          renderProxyProfilesUI(r.state);
        }
        showToast(nxt > 0 ? `Фоновое обновление «${p.name}»: каждые ${nxt} мин` : `Фоновое обновление «${p.name}»: ВЫКЛ`, 'info');
      });
      actions.appendChild(btnBg);

      const btnRen = document.createElement('button');
      btnRen.type = 'button';
      btnRen.className = 'bracket-btn dim-text';
      btnRen.textContent = '[Имя]';
      btnRen.title = 'Переименовать профиль';
      btnRen.addEventListener('click', () => {
        showTuiPrompt('ПЕРЕИМЕНОВАТЬ ПРОФИЛЬ', 'Введите новое название профиля:', p.name || '', false, async (v) => {
          if (!v) return;
          const r = await window.pywebview.api.update_proxy_profile(p.id, v, null, null, null, null);
          if (r && r.state) {
            renderProxyUI(r.state);
            renderProxyProfilesUI(r.state);
          }
          showToast(r && r.success ? `Переименовано: ${v}` : ((r && r.error) || 'Ошибка'), r && r.success ? 'ok' : 'err');
        });
      });
      actions.appendChild(btnRen);

      const btnDup = document.createElement('button');
      btnDup.type = 'button';
      btnDup.className = 'bracket-btn dim-text';
      btnDup.textContent = '[Копия]';
      btnDup.title = 'Дублировать профиль (с нодами и фильтрами)';
      btnDup.addEventListener('click', async () => {
        const r = await window.pywebview.api.duplicate_proxy_profile(p.id, null);
        if (r && r.state) {
          renderProxyUI(r.state);
          renderProxyProfilesUI(r.state);
        }
        showToast(r && r.success ? `Создана копия «${p.name}»` : ((r && r.error) || 'Ошибка'), r && r.success ? 'ok' : 'err');
      });
      actions.appendChild(btnDup);

      if (profiles.length > 1) {
        const btnDel = document.createElement('button');
        btnDel.type = 'button';
        btnDel.className = 'bracket-btn red';
        btnDel.textContent = '[×]';
        btnDel.title = 'Удалить профиль';
        btnDel.addEventListener('click', () => {
          showConfirmModal(
            `Удалить профиль «${p.name}» и его сохранённые ноды?`,
            async () => {
              const r = await window.pywebview.api.delete_proxy_profile(p.id);
              if (r && r.state) {
                renderProxyUI(r.state);
                renderProxyProfilesUI(r.state);
              }
              showToast(r && r.success ? `Профиль «${p.name}» удалён` : ((r && r.error) || 'Ошибка удаления'), r && r.success ? 'info' : 'err');
            },
            null,
            {
              title: 'УДАЛЕНИЕ ПРОФИЛЯ ПРОКСИ',
              yesLabel: '[ Удалить ]',
              noLabel: '[ Отмена (Esc) ]',
            }
          );
        });
        actions.appendChild(btnDel);
      }

      bottom.appendChild(meta);
      bottom.appendChild(actions);
      item.appendChild(top);
      item.appendChild(bottom);
      el.proxyProfilesList.appendChild(item);
    });

    scheduleWindowHeightSync(false);
  }

  if (el.btnPxpNewUrl) {
    el.btnPxpNewUrl.addEventListener('click', () => {
      showTuiPrompt('НОВЫЙ ПРОФИЛЬ ПРОКСИ (URL)', 'Введите название профиля (например: YTM Clean или Скорость):', '', false, (name) => {
        if (!name) return;
        const defaultUrl = (appState.proxyStateCache && appState.proxyStateCache.subscription_url) || '';
        setTimeout(() => {
          showTuiPrompt(`URL ПОДПИСКИ ДЛЯ «${name}»`, 'Введите ссылку на подписку (Clash YAML / Base64):', defaultUrl, false, async (url) => {
            if (!url) return;
            const r = await window.pywebview.api.create_proxy_profile(name, 'url', url, null, 'ytm403');
            if (r && r.state) {
              renderProxyUI(r.state);
              renderProxyProfilesUI(r.state);
            }
            showToast(r && r.success ? `Профиль «${name}» создан` : ((r && r.error) || 'Ошибка создания'), r && r.success ? 'ok' : 'err');
          });
        }, 50);
      });
    });
  }

  if (el.btnPxpNewCustom) {
    el.btnPxpNewCustom.addEventListener('click', () => {
      showTuiPrompt('НОВЫЙ ПРОФИЛЬ (СВОЙ СПИСОК)', 'Введите название профиля:', '', false, async (name) => {
        if (!name) return;
        const r = await window.pywebview.api.create_proxy_profile(name, 'custom', null, '', 'base');
        if (r && r.success && r.profile_id) {
          if (r.state) {
            renderProxyUI(r.state);
            renderProxyProfilesUI(r.state);
          }
          // Do NOT switch active 12211 to an empty profile (keeps live sing-box running!)
          appState.editingCustomProfileId = r.profile_id;
          appState.editingCustomProfileName = name;
          showToast(`Профиль «${name}» создан — вставьте ноды и нажмите Сохранить`, 'ok');
          openQuickScreen(el.screenSettingsCustomProxies);
        } else {
          showToast((r && r.error) || 'Ошибка создания профиля', 'err');
        }
      });
    });
  }

  if (el.btnPxpSharedSame) {
    el.btnPxpSharedSame.addEventListener('click', async () => {
      const r = await window.pywebview.api.set_shared_proxy_profile('');
      if (r && r.state) {
        renderProxyUI(r.state);
        renderProxyProfilesUI(r.state);
      }
      showToast('Порт 10808 теперь следует за активным профилем', 'info');
    });
  }

  // Custom Proxies Editor (supports editing any specific profile without interrupting live sing-box)
  async function loadCustomProxiesEditor() {
    const pid = appState.editingCustomProfileId || null;
    const pname = appState.editingCustomProfileName
      || (appState.proxyStateCache && appState.proxyStateCache.active_profile_name)
      || 'Основной';
    if (el.customProxiesTitle) {
      el.customProxiesTitle.textContent = `Свой список прокси — [${pname}]`;
    }
    const r = await window.pywebview.api.get_custom_proxies(pid);
    el.customProxiesTextarea.value = (r && r.text) || '';
    el.customProxiesTextarea.focus();
  }
  el.btnCustomPxSave.addEventListener('click', async () => {
    const pid = appState.editingCustomProfileId || null;
    const pname = appState.editingCustomProfileName || '';
    const rawText = el.customProxiesTextarea.value || '';
    const r = await window.pywebview.api.save_custom_proxies(rawText, pid);
    if (r && r.success) {
      await window.pywebview.api.set_proxy_source('custom', null, pid);
      showToast(`Сохранено (${r.compressed_bytes} Б), запуск проверки...`, 'ok');
      showScreen(el.screenSettingsProxy);
      if (rawText.trim()) {
        setTimeout(() => triggerManualProxySync(pid, pname), 60);
      }
    } else {
      showToast((r && r.error) || 'Ошибка сохранения', 'err');
    }
  });
  el.btnCustomPxImport.addEventListener('click', async () => {
    const r = await window.pywebview.api.import_custom_proxies_file();
    if (r && r.success) {
      el.customProxiesTextarea.value = r.text || '';
      showToast(`Загружен файл: ${r.filename}`, 'ok');
    } else if (r && !r.cancelled) {
      showToast(r.error || 'Ошибка импорта', 'err');
    }
  });
  el.btnCustomPxUrlMode.addEventListener('click', async () => {
    const pid = appState.editingCustomProfileId || null;
    await window.pywebview.api.set_proxy_source('url', null, pid);
    showToast('Источник переключен на URL-подписку', 'ok');
    goBack();
  });

  // CookHook (YouTube only)
  async function loadCookhookState() {
    renderCookhookUI(await window.pywebview.api.get_cookhook_state());
  }
  function renderCookhookUI(s) {
    setCookieBadge(el.ckStatusYt, s.youtube_status, s.youtube_status);
    el.ckStatusPinned.textContent = s.pinned_browser || 'Не выбран';
    el.ckStatusCdp.textContent = s.cdp_status || 'Не активен';
    el.ckStatusCdp.className = s.cdp_active ? 'green-text' : 'dim-text';
    el.ckStatusSession.textContent = `${s.total_cookies || 0} кук YT от ${s.session_date || '-'}`;
  }
  function appendCookhookLog(cls, text) {
    const item = document.createElement('div');
    const ts = new Date().toTimeString().split(' ')[0];
    item.className = `log-item ${cls}`;
    item.textContent = `[${ts}] ${text}`;
    el.cookhookLogItems.appendChild(item);
    el.cookhookLogItems.scrollTop = el.cookhookLogItems.scrollHeight;
  }

  async function runCookhookExtract(allowRestart) {
    el.btnCkRetryRestart.classList.add('hidden');
    el.cookhookLogItems.innerHTML = '';
    appendCookhookLog('info', allowRestart ? '-> Сбор кук (с мягким перезапуском браузера)...' : '-> Запуск сбора кук YouTube...');
    const r = await window.pywebview.api.start_cookie_extraction(allowRestart);
    if (!r.success) appendCookhookLog('error', `[ERR] ${r.error || 'Ошибка запуска'}`);
  }

  document.getElementById('row-ck-extract').addEventListener('click', () => runCookhookExtract(false));
  el.btnCkRetryRestart.addEventListener('click', () => runCookhookExtract(true));
  document.getElementById('row-ck-choose-browser').addEventListener('click', () => showScreen(el.screenSettingsBrowsers));
  document.getElementById('row-ck-shortcuts').addEventListener('click', () => showScreen(el.screenSettingsShortcuts));

  window.onCookhookStep = function (step) {
    const t = (step.type || '').toLowerCase();
    if (t === 'step_start') appendCookhookLog('info', `-> ${step.message}`);
    else if (t === 'step_success') appendCookhookLog('success', `[OK] ${step.message}`);
    else if (t === 'step_warning') appendCookhookLog('warning', `[!] ${step.message}`);
    else if (t === 'step_error') appendCookhookLog('error', `[ERR] ${step.message}`);
    else if (t === 'account_info') appendCookhookLog('info', `[Аккаунт] ${step.message}`);
    else appendCookhookLog('', step.message);
  };
  window.onCookhookComplete = function (res, state) {
    if (res && res.success) {
      appendCookhookLog('success', `[OK] Сохранено кук YouTube: ${res.total_cookies}`);
      showToast(`Собрано кук YT: ${res.total_cookies}`, 'ok');
    } else {
      appendCookhookLog('error', `[ERR] ${(res && res.error) || 'Ошибка сбора'}`);
      if (res && res.error_code === 'NO_CDP_ACTIVE') {
        el.btnCkRetryRestart.classList.remove('hidden');
      }
    }
    if (state) renderCookhookUI(state);
  };

  el.btnAccountCardClose.addEventListener('click', () => el.cookhookAccountCard.classList.add('hidden'));
  document.getElementById('row-ck-account').addEventListener('click', async () => {
    if (!el.cookhookAccountCard.classList.contains('hidden')) {
      el.cookhookAccountCard.classList.add('hidden');
      return;
    }
    el.ckAccountLoading.classList.remove('hidden');
    el.ckAccountBody.classList.add('hidden');
    el.cookhookAccountCard.classList.remove('hidden');
    try {
      const r = await window.pywebview.api.get_account_info();
      if (!r || !r.success || !r.info) {
        el.cookhookAccountCard.classList.add('hidden');
        showToast((r && r.error) || 'Данные аккаунта недоступны', 'err');
        return;
      }
      const info = r.info;
      const acct = info.youtube_account || {};
      const yt = info.youtube || {};
      const meta = info.metadata || {};
      const name = acct.name || (yt.is_authenticated ? 'Авторизован' : 'Гость / нет кук');
      el.ckAccountName.textContent = name;
      el.ckAccountBadgePremium.classList.toggle('hidden', !acct.is_premium);
      if (acct.avatar_url) {
        el.ckAccountAvatarImg.src = acct.avatar_url;
        el.ckAccountAvatarImg.classList.remove('hidden');
        el.ckAccountAvatarPlaceholder.classList.add('hidden');
      } else {
        el.ckAccountAvatarImg.classList.add('hidden');
        el.ckAccountAvatarPlaceholder.classList.remove('hidden');
        el.ckAccountAvatarPlaceholder.textContent = (name.charAt(0) || 'Y').toUpperCase();
      }
      el.ckAccountHandle.textContent = acct.handle || '';
      el.ckAccountEmail.textContent = acct.email || '';
      el.ckAccountCookiesCount.textContent = String(yt.total_count ?? info.total_cookies ?? 0);
      el.ckAccountExpiry.textContent = yt.expires_in_days != null ? `${Math.round(yt.expires_in_days)} дн.` : '-';
      el.ckAccountSource.textContent = meta.browser || '-';
      el.ckAccountLoading.classList.add('hidden');
      el.ckAccountBody.classList.remove('hidden');
    } catch (e) {
      el.cookhookAccountCard.classList.add('hidden');
      showToast('Ошибка проверки аккаунта', 'err');
    }
  });

  document.getElementById('row-ck-export').addEventListener('click', async () => {
    const r = await window.pywebview.api.export_cookies_txt();
    if (r.cancelled) return;
    if (r.success) showToast(`Экспортировано: ${r.path}`, 'ok', 4000);
    else showToast(r.error || 'Ошибка экспорта', 'err');
  });

  // Shortcuts
  async function loadShortcutsList() {
    const mySeq = ++appState.shortcutsReqSeq;
    if (!el.shortcutsListContainer.querySelector('.selection-item')) {
      el.shortcutsListContainer.innerHTML = '<div class="dim-text" style="padding:10px;">Сканирование ярлыков...</div>';
      scheduleWindowHeightSync(false);
    }
    try {
      const list = await window.pywebview.api.get_shortcuts();
      if (mySeq !== appState.shortcutsReqSeq) return;
      renderShortcutsUI(list);
    } catch (e) {
      if (mySeq !== appState.shortcutsReqSeq) return;
      el.shortcutsListContainer.innerHTML = '<div class="red-text" style="padding:10px;">Ошибка сканирования ярлыков.</div>';
      showToast('Не удалось получить список ярлыков', 'err');
    }
  }
  function formatShortcutStatusHtml(sc) {
    if (!sc.is_patched) {
      return '<span class="dim-text">[НЕ ПРОПАТЧЕН]</span>';
    }
    const portStr = sc.cdp_port ? `: ${sc.cdp_port}` : '';
    const udStr = sc.has_cdp_user_data ? ' + UD' : '';
    return `<span class="green-text">[ПРОПАТЧЕН${portStr}${udStr}]</span>`;
  }

  async function executePatchSingleShortcut(sc, wantPatch, allowClose, statusCell) {
    if (appState.isPatchingShortcut) return;
    appState.isPatchingShortcut = true;
    if (statusCell) statusCell.innerHTML = '<span class="yellow-text">[...]</span>';
    try {
      const targetId = sc.id || sc.path;
      const r = await window.pywebview.api.patch_shortcut(targetId, wantPatch, Boolean(allowClose));
      if (r && Array.isArray(r.shortcuts)) {
        renderShortcutsUI(r.shortcuts);
      } else if (statusCell) {
        statusCell.innerHTML = formatShortcutStatusHtml(sc);
      }
      if (r && r.success) {
        showToast(wantPatch ? `Пропатчено: ${sc.browser_name}` : `Восстановлено: ${sc.browser_name}`, 'ok');
      } else if (r && r.error_code === 'BROWSER_RUNNING' && !allowClose) {
        const bname = r.browser_name || sc.browser_name || 'браузер';
        showConfirmModal(
          `Для работы CDP в Chromium 136+ нужно один раз перенастроить папку профиля (User Data → User Data Real с обратным junction, все вкладки и данные сохранятся). Закрыть ${bname} и пропатчить сейчас?`,
          () => executePatchSingleShortcut(sc, wantPatch, true, null),
          null,
          {
            title: 'НАСТРОЙКА USER DATA ДЛЯ CDP',
            yesLabel: '[ Закрыть браузер и пропатчить ]',
            noLabel: '[ Отмена (Esc) ]',
          }
        );
      } else {
        showToast((r && r.error) || 'Не удалось изменить ярлык', 'err', 4500);
      }
    } catch (e) {
      if (statusCell) statusCell.innerHTML = formatShortcutStatusHtml(sc);
      showToast('Ошибка изменения ярлыка', 'err');
    } finally {
      appState.isPatchingShortcut = false;
    }
  }

  async function executePatchAllShortcuts(doPatch, allowClose) {
    if (appState.isPatchingShortcut) return;
    appState.isPatchingShortcut = true;
    try {
      const r = await window.pywebview.api.patch_all_shortcuts(Boolean(doPatch), Boolean(allowClose));
      if (r && Array.isArray(r.shortcuts)) renderShortcutsUI(r.shortcuts);
      if (r && r.error_code === 'BROWSER_RUNNING' && !allowClose) {
        const names = (r.running_browsers && r.running_browsers.length)
          ? r.running_browsers.join(', ')
          : 'открытые браузеры';
        showConfirmModal(
          `Для работы CDP в Chromium 136+ нужно один раз перенастроить папку User Data → User Data Real (с обратным junction). Закрыть ${names} и пропатчить все ярлыки и URL-записи сейчас?`,
          () => executePatchAllShortcuts(doPatch, true),
          null,
          {
            title: 'НАСТРОЙКА USER DATA ДЛЯ CDP',
            yesLabel: '[ Закрыть браузеры и пропатчить ]',
            noLabel: '[ Отмена (Esc) ]',
          }
        );
        return;
      }
      if (r && r.success) {
        if (doPatch) {
          const failNote = r.failed ? ` (пропущено: ${r.failed})` : '';
          showToast(`Пропатчено: ${r.affected || 0}${failNote}`, r.failed && !r.affected ? 'err' : 'ok', 4200);
        } else {
          showToast(`Восстановлено: ${r.affected || 0}`, 'ok');
        }
      } else {
        showToast((r && r.error) || (doPatch ? 'Ошибка патчинга ярлыков' : 'Ошибка восстановления ярлыков'), 'err', 4500);
      }
    } finally {
      appState.isPatchingShortcut = false;
    }
  }

  function renderShortcutsUI(list) {
    el.shortcutsListContainer.innerHTML = '';
    if (!Array.isArray(list) || list.length === 0) {
      el.shortcutsListContainer.innerHTML = '<div class="dim-text" style="padding:10px;">Ярлыков и URL-записей браузеров не найдено.</div>';
      scheduleWindowHeightSync(false);
      return;
    }
    list.forEach((sc, i) => {
      const item = document.createElement('div');
      item.className = 'selection-item';
      const isReg = sc.kind === 'registry';
      const kindBadge = `<span class="shortcut-kind-badge ${isReg ? 'reg' : ''}">${isReg ? 'URL' : 'LNK'}</span>`;
      item.innerHTML = `<div style="min-width:0;flex:1;"><span class="cyan-text">[${i + 1}] </span>${kindBadge}<span class="sc-title"></span><div class="dim-text sc-path" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></div></div><div class="selection-status" style="flex-shrink:0;margin-left:8px;"></div>`;
      item.querySelector('.sc-title').textContent = `${sc.browser_name} (${sc.location_label})`;
      item.querySelector('.sc-path').textContent = sc.path;
      const statusCell = item.querySelector('.selection-status');
      statusCell.innerHTML = formatShortcutStatusHtml(sc);
      item.addEventListener('click', () => executePatchSingleShortcut(sc, !sc.is_patched, false, statusCell));
      el.shortcutsListContainer.appendChild(item);
    });
    scheduleWindowHeightSync(false);
  }
  el.btnShortcutsPatchAll.addEventListener('click', () => executePatchAllShortcuts(true, false));
  el.btnShortcutsRestoreAll.addEventListener('click', () => executePatchAllShortcuts(false, false));

  // Browsers
  async function loadBrowsersList(forceRescan = false) {
    const mySeq = ++appState.browsersReqSeq;
    if (forceRescan || !el.browsersListContainer.querySelector('.selection-item')) {
      el.browsersListContainer.innerHTML = '<div class="dim-text" style="padding:10px;">Сканирование браузеров...</div>';
      scheduleWindowHeightSync(false);
    }
    try {
      const list = forceRescan
        ? await window.pywebview.api.rescan_browsers()
        : await window.pywebview.api.get_browser_profiles(false);
      if (mySeq !== appState.browsersReqSeq) return;
      renderBrowsersUI(list);
    } catch (e) {
      if (mySeq !== appState.browsersReqSeq) return;
      el.browsersListContainer.innerHTML = '<div class="red-text" style="padding:10px;">Ошибка сканирования браузеров.</div>';
      showToast('Не удалось получить список браузеров', 'err');
    }
  }
  function renderBrowsersUI(list) {
    el.browsersListContainer.innerHTML = '';
    if (!Array.isArray(list) || list.length === 0) {
      el.browsersListContainer.innerHTML = '<div class="dim-text" style="padding:10px;">Профилей браузеров не найдено.</div>';
      scheduleWindowHeightSync(false);
      return;
    }
    list.forEach((b, i) => {
      const item = document.createElement('div');
      item.className = 'selection-item' + (b.is_pinned ? ' selected' : '');
      item.innerHTML = `<div><span class="cyan-text">[${i + 1}] </span><span></span><div class="dim-text" style="font-size:11px;"></div></div><div class="selection-status"></div>`;
      item.querySelector('span:nth-child(2)').textContent = b.display_title;
      item.querySelector('.dim-text').textContent = b.exe_path;
      const statusCell = item.querySelector('.selection-status');
      if (b.is_pinned) statusCell.innerHTML = '<span class="green-text">[Закреплен]</span>';
      item.addEventListener('click', async () => {
        if (appState.isPinningBrowser) return;
        appState.isPinningBrowser = true;
        statusCell.innerHTML = '<span class="yellow-text">[...]</span>';
        try {
          const r = await window.pywebview.api.pin_browser_profile(b.exe_path, b.profile_name);
          if (r && Array.isArray(r.profiles)) {
            renderBrowsersUI(r.profiles);
          }
          if (r && r.success) {
            showToast(`Закреплен: ${b.browser_name} (${b.profile_display_name || b.profile_name})`, 'ok');
            if (!r.profiles) loadBrowsersList(false);
          } else {
            statusCell.innerHTML = b.is_pinned ? '<span class="green-text">[Закреплен]</span>' : '';
            showToast((r && r.error) || 'Не удалось закрепить браузер', 'err');
          }
        } catch (e) {
          statusCell.innerHTML = b.is_pinned ? '<span class="green-text">[Закреплен]</span>' : '';
          showToast('Ошибка закрепления профиля', 'err');
        } finally {
          appState.isPinningBrowser = false;
        }
      });
      el.browsersListContainer.appendChild(item);
    });
    scheduleWindowHeightSync(false);
  }
  el.btnBrowsersRescan.addEventListener('click', () => loadBrowsersList(true));
  el.btnBrowsersUnpin.addEventListener('click', async () => {
    if (appState.isPinningBrowser) return;
    appState.isPinningBrowser = true;
    try {
      const r = await window.pywebview.api.unpin_browser_profile();
      if (r && Array.isArray(r.profiles)) {
        renderBrowsersUI(r.profiles);
      } else {
        loadBrowsersList(false);
      }
      showToast(r && r.success ? 'Закрепление сброшено (авто-поиск)' : ((r && r.error) || 'Ошибка сброса'), r && r.success ? 'info' : 'err');
    } finally {
      appState.isPinningBrowser = false;
    }
  });

  // Windows Integration
  let winintLastState = null;
  async function loadWindowsIntegrationState() {
    renderWinintUI(await window.pywebview.api.get_windows_integration_state());
  }
  function renderWinintUI(s) {
    winintLastState = s || null;
    el.winintModeLabel.textContent = s.mode_label || 'Python';
    el.winintTargetFile.textContent = s.target_file || '';
    if (el.winintInstallStatus) {
      if (s.running_from_local_appdata) {
        el.winintInstallStatus.textContent = `Установлена (${s.local_install_dir || 'LocalAppData'})`;
        el.winintInstallStatus.className = 'green-text';
      } else if (s.installed_in_local_appdata) {
        el.winintInstallStatus.textContent = `Portable (есть копия в LocalAppData)`;
        el.winintInstallStatus.className = 'yellow-text';
      } else {
        el.winintInstallStatus.textContent = 'Portable (не установлена в LocalAppData)';
        el.winintInstallStatus.className = 'dim-text';
      }
    }
    if (el.valWinInstallLocal) {
      if (s.running_from_local_appdata) {
        el.valWinInstallLocal.textContent = '[ Установлена ]';
        el.valWinInstallLocal.className = 'dim-text';
      } else if (s.installed_in_local_appdata) {
        el.valWinInstallLocal.textContent = '[ Переустановить ]';
        el.valWinInstallLocal.className = 'yellow-text';
      } else {
        el.valWinInstallLocal.textContent = '[ Установить ]';
        el.valWinInstallLocal.className = 'green-text';
      }
    }
    updateToggleBtn(el.btnWinAutostart, s.autostart_enabled);
    updateToggleBtn(el.btnWinCtx, s.context_menu_enabled);
    updateToggleBtn(el.btnWinStartMenu, s.start_menu_enabled);
  }
  document.getElementById('row-win-autostart').addEventListener('click', async () => {
    const r = await window.pywebview.api.toggle_autostart();
    if (r.state) renderWinintUI(r.state);
    showToast(r.success ? 'Автозагрузка обновлена' : 'Ошибка настройки автозагрузки', r.success ? 'ok' : 'err');
  });
  document.getElementById('row-win-ctx').addEventListener('click', async () => {
    const r = await window.pywebview.api.toggle_context_menu();
    if (r.state) renderWinintUI(r.state);
    showToast(r.success ? 'Контекстное меню обновлено' : 'Ошибка контекстного меню', r.success ? 'ok' : 'err');
  });
  document.getElementById('row-win-startmenu').addEventListener('click', async () => {
    const r = await window.pywebview.api.toggle_start_menu_shortcut();
    if (r.state) renderWinintUI(r.state);
    showToast(
      r.success
        ? (r.state && r.state.start_menu_enabled ? 'Программа добавлена в Меню Пуск (shell:programs)' : 'Ярлык удален из Меню Пуск')
        : 'Ошибка регистрации в Меню Пуск',
      r.success ? 'ok' : 'err'
    );
  });
  document.getElementById('row-win-shortcut').addEventListener('click', async () => {
    const r = await window.pywebview.api.create_desktop_shortcut();
    showToast(r.success ? 'Ярлык создан на Рабочем столе' : 'Не удалось создать ярлык', r.success ? 'ok' : 'err');
  });
  if (el.rowWinInstallLocal) {
    el.rowWinInstallLocal.addEventListener('click', () => {
      if (winintLastState && winintLastState.running_from_local_appdata) {
        showToast('Программа уже установлена и запущена из LocalAppData', 'info');
        return;
      }
      showConfirmModal(
        'Программа будет скопирована в %LOCALAPPDATA%\\yt-dlp-wrapper\\app, ярлыки и активные интеграции Windows обновятся на новый путь, после чего приложение перезапустится оттуда (исходную portable-папку можно будет удалить). Продолжить?',
        async () => {
          showToast('Установка в LocalAppData...', 'info', 4000);
          const r = await window.pywebview.api.install_to_local_appdata();
          if (r && r.state) renderWinintUI(r.state);
          if (r && r.success) {
            showToast(r.message || 'Программа установлена в LocalAppData', 'ok', 4500);
          } else {
            showToast((r && r.error) || 'Ошибка установки в LocalAppData', 'err', 5000);
          }
        },
        null,
        {
          title: 'УСТАНОВКА ПРОГРАММЫ В LOCALAPPDATA',
          yesLabel: '[ Установить ]',
          noLabel: '[ Отмена (Esc) ]',
        }
      );
    });
  }
  document.getElementById('row-win-full-reset').addEventListener('click', () => {
    showConfirmModal(
      'Будут удалены все настройки, прокси, куки и история из реестра, отключены автозагрузка, контекстное меню и ярлыки, восстановлены ярлыки браузеров и очищены временные файлы (%LOCALAPPDATA%\\yt-dlp-wrapper). Продолжить?',
      async () => {
        const r = await window.pywebview.api.full_reset_program();
        if (r && r.state) renderWinintUI(r.state);
        if (r && r.success) {
          showToast('Все настройки и хвосты программы сброшены', 'ok', 4500);
        } else {
          showToast((r && r.error) || 'Ошибка полного сброса', 'err', 4500);
        }
      },
      null,
      {
        title: 'ПОЛНЫЙ СБРОС ПРОГРАММЫ',
        yesLabel: '[ Сбросить всё ]',
        noLabel: '[ Отмена (Esc) ]',
      }
    );
  });

  // yt-dlp Core & Self-Updater
  async function loadYtdlpState() {
    try {
      renderYtdlpUI(await window.pywebview.api.get_ytdlp_state());
    } catch (e) { /* ignore */ }
  }

  function renderYtdlpUI(s) {
    if (!s || !el.ytdlpStatusActive) return;
    const srcTag = s.is_overlay ? '[Обновлена]' : '[Встроенная]';
    el.ytdlpStatusActive.textContent = `${s.active_version || '-'} ${srcTag}`;
    el.ytdlpStatusActive.className = s.is_overlay ? 'green-text' : 'cyan-text';

    el.ytdlpStatusEjs.textContent = s.ejs_version || '-';
    if (s.latest_version) {
      el.ytdlpStatusLatest.textContent = s.update_available
        ? `${s.latest_version} [Доступно обновление]`
        : `${s.latest_version} [Актуальна]`;
      el.ytdlpStatusLatest.className = s.update_available ? 'green-text' : 'dim-text';
    } else {
      el.ytdlpStatusLatest.textContent = '—';
      el.ytdlpStatusLatest.className = 'dim-text';
    }
    el.ytdlpStatusChecked.textContent = s.last_checked_at || 'Не проверялась';

    if (el.ytdlpRestartNote) {
      el.ytdlpRestartNote.classList.toggle('hidden', !s.restart_required);
    }
    if (el.ytdlpUpdateIndicator) {
      const running = Boolean(s.running);
      el.ytdlpUpdateIndicator.classList.toggle('hidden', !running);
      if (running && s.stage_message) {
        el.ytdlpUpdateIndicator.textContent = `[~] ${s.stage_message}`;
      }
    }
    if (el.valYtdlpUpdateAction) {
      el.valYtdlpUpdateAction.textContent = s.update_available
        ? `Установить ${s.latest_version}`
        : 'Проверить / переустановить';
    }
    if (el.rowYtdlpRollback) {
      el.rowYtdlpRollback.classList.toggle('hidden', !s.is_overlay);
      if (el.valYtdlpBundled) {
        el.valYtdlpBundled.textContent = s.bundled_version || '-';
      }
    }
    scheduleWindowHeightSync(false);
  }

  const rowYtdlpCheck = document.getElementById('row-ytdlp-check');
  if (rowYtdlpCheck) {
    rowYtdlpCheck.addEventListener('click', async () => {
      if (el.ytdlpUpdateIndicator) {
        el.ytdlpUpdateIndicator.textContent = '[~] Проверка версии на PyPI...';
        el.ytdlpUpdateIndicator.classList.remove('hidden');
      }
      const r = await window.pywebview.api.check_ytdlp_update();
      if (el.ytdlpUpdateIndicator) el.ytdlpUpdateIndicator.classList.add('hidden');
      if (r && r.state) renderYtdlpUI(r.state);
      if (r && r.success) {
        const st = r.state || {};
        showToast(
          st.update_available
            ? `Доступна новая версия yt-dlp ${st.latest_version}`
            : `Установлена актуальная версия yt-dlp ${st.active_version}`,
          st.update_available ? 'ok' : 'info'
        );
      } else {
        showToast((r && r.error) || 'Не удалось проверить обновления yt-dlp', 'err', 4500);
      }
    });
  }
  const rowYtdlpUpdate = document.getElementById('row-ytdlp-update');
  if (rowYtdlpUpdate) {
    rowYtdlpUpdate.addEventListener('click', async () => {
      if (el.ytdlpUpdateIndicator) {
        el.ytdlpUpdateIndicator.textContent = '[~] Запуск обновления yt-dlp...';
        el.ytdlpUpdateIndicator.classList.remove('hidden');
      }
      const r = await window.pywebview.api.start_ytdlp_update(false);
      if (!r || !r.success) {
        if (el.ytdlpUpdateIndicator) el.ytdlpUpdateIndicator.classList.add('hidden');
        showToast((r && r.error) || 'Не удалось запустить обновление', 'err');
      }
    });
  }
  if (el.rowYtdlpRollback) {
    el.rowYtdlpRollback.addEventListener('click', async () => {
      const r = await window.pywebview.api.rollback_ytdlp();
      if (r && r.state) renderYtdlpUI(r.state);
      showToast(
        (r && r.success) ? (r.message || 'Откат выполнен') : ((r && r.error) || 'Ошибка отката'),
        (r && r.success) ? 'info' : 'err',
        4000
      );
    });
  }

  window.onYtdlpUpdateProgress = function (d) {
    if (!el.ytdlpUpdateIndicator) return;
    el.ytdlpUpdateIndicator.classList.remove('hidden');
    el.ytdlpUpdateIndicator.textContent = `[~] ${(d && d.message) || 'Обновление yt-dlp...'}`;
    scheduleWindowHeightSync(false);
  };
  window.onYtdlpUpdateComplete = function (res, state) {
    if (el.ytdlpUpdateIndicator) el.ytdlpUpdateIndicator.classList.add('hidden');
    if (state) renderYtdlpUI(state);
    if (res && res.success) {
      if (res.updated) {
        showToast(`yt-dlp обновлён до ${res.version} (применится при следующем открытии)`, 'ok', 4500);
      } else {
        showToast(res.message || 'Уже установлена актуальная версия yt-dlp', 'info');
      }
    } else if (res && res.error) {
      showToast(`Ошибка обновления yt-dlp: ${res.error}`, 'err', 5000);
    }
  };

  // App Self-Updater (GitHub Releases)
  async function loadAppUpdateState() {
    try {
      renderAppUpdateUI(await window.pywebview.api.get_app_update_state());
    } catch (e) { /* ignore */ }
  }

  function renderAppUpdateUI(s) {
    if (!s || !el.appupdStatusCurrent) return;
    el.appupdStatusCurrent.textContent = `v${s.current_version || '-'}`;
    if (s.latest_version) {
      el.appupdStatusLatest.textContent = s.update_available
        ? `v${s.latest_version} [Доступно обновление]`
        : `v${s.latest_version} [Актуальна]`;
      el.appupdStatusLatest.className = s.update_available ? 'green-text' : 'dim-text';
    } else {
      el.appupdStatusLatest.textContent = '—';
      el.appupdStatusLatest.className = 'dim-text';
    }
    el.appupdStatusChecked.textContent = s.last_checked_at || 'Не проверялась';

    if (el.appupdDevNote) {
      el.appupdDevNote.classList.toggle('hidden', !s.is_dev_checkout);
    }
    if (el.appupdIndicator) {
      const showInd = Boolean(s.running || s.pending_restart);
      el.appupdIndicator.classList.toggle('hidden', !showInd);
      if (showInd && s.stage_message) {
        el.appupdIndicator.textContent = `[~] ${s.stage_message}`;
      }
    }
    if (el.valAppupdAction) {
      el.valAppupdAction.textContent = s.update_available
        ? `Установить v${s.latest_version} и перезапустить`
        : 'Проверить / обновить';
    }
    scheduleWindowHeightSync(false);
  }

  const rowAppupdCheck = document.getElementById('row-appupd-check');
  if (rowAppupdCheck) {
    rowAppupdCheck.addEventListener('click', async () => {
      if (el.appupdIndicator) {
        el.appupdIndicator.textContent = '[~] Проверка релиза на GitHub...';
        el.appupdIndicator.classList.remove('hidden');
      }
      const r = await window.pywebview.api.check_app_update();
      if (el.appupdIndicator) el.appupdIndicator.classList.add('hidden');
      if (r && r.state) renderAppUpdateUI(r.state);
      if (r && r.success) {
        const st = r.state || {};
        if (r.no_releases) {
          showToast('Опубликованных релизов на GitHub пока нет', 'info');
        } else {
          showToast(
            st.update_available
              ? `Доступна новая версия программы v${st.latest_version}`
              : `Установлена актуальная версия v${st.current_version}`,
            st.update_available ? 'ok' : 'info'
          );
        }
      } else {
        showToast((r && r.error) || 'Не удалось проверить обновления программы', 'err', 4500);
      }
    });
  }
  const rowAppupdUpdate = document.getElementById('row-appupd-update');
  if (rowAppupdUpdate) {
    rowAppupdUpdate.addEventListener('click', async () => {
      if (el.appupdIndicator) {
        el.appupdIndicator.textContent = '[~] Запуск обновления программы...';
        el.appupdIndicator.classList.remove('hidden');
      }
      const r = await window.pywebview.api.start_app_update(false);
      if (!r || !r.success) {
        if (el.appupdIndicator) el.appupdIndicator.classList.add('hidden');
        showToast((r && r.error) || 'Не удалось запустить обновление', 'err', 4500);
      }
    });
  }

  window.onAppUpdateProgress = function (d) {
    if (!el.appupdIndicator) return;
    el.appupdIndicator.classList.remove('hidden');
    el.appupdIndicator.textContent = `[~] ${(d && d.message) || 'Обновление программы...'}`;
    scheduleWindowHeightSync(false);
  };
  window.onAppUpdateComplete = function (res, state) {
    if (el.appupdIndicator) el.appupdIndicator.classList.add('hidden');
    if (state) renderAppUpdateUI(state);
    if (res && res.success) {
      if (res.restarting) {
        showToast(`Установка v${res.version} — перезапуск...`, 'ok', 4000);
      } else if (res.pending_restart) {
        showToast(res.message || 'Обновление скачано и установится после загрузок', 'ok', 4500);
      } else {
        showToast(res.message || 'Установлена актуальная версия программы', 'info');
      }
    } else if (res && res.error) {
      showToast(`Ошибка обновления: ${res.error}`, 'err', 5000);
    }
  };

  // Download History Screen
  function formatHistoryTime(ts) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d.getDate())}.${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function formatHistorySize(bytes) {
    const n = Number(bytes) || 0;
    if (n <= 0) return '';
    if (n >= 1024 * 1024 * 1024) return `${(n / (1024 * 1024 * 1024)).toFixed(2)} ГБ`;
    if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} МБ`;
    if (n >= 1024) return `${Math.round(n / 1024)} КБ`;
    return `${n} Б`;
  }

  async function loadHistoryList() {
    try {
      appState.historyEntries = (await window.pywebview.api.get_history()) || [];
    } catch (_) {
      appState.historyEntries = [];
    }
    renderHistoryUI();
  }

  function renderHistoryUI() {
    if (!el.historyListContainer) return;
    const all = appState.historyEntries || [];
    if (el.historyCount) el.historyCount.textContent = `(${all.length})`;
    if (el.btnHistoryClear) el.btnHistoryClear.classList.toggle('hidden', all.length === 0);

    const filter = appState.historyFilter || 'all';
    const q = (appState.historyQuery || '').trim().toLowerCase();
    const filtered = all.filter((item) => {
      if (filter === 'video' && item.kind !== 'video') return false;
      if (filter === 'audio' && item.kind !== 'audio') return false;
      if (q) {
        const hay = `${item.title || ''} ${item.author || ''} ${item.format_label || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    el.historyListContainer.innerHTML = '';
    if (filtered.length === 0) {
      const msg = all.length === 0 ? 'История загрузок пока пуста.' : 'Ничего не найдено по фильтру.';
      el.historyListContainer.innerHTML = `<div class="dim-text" style="padding:12px;">${msg}</div>`;
      scheduleWindowHeightSync(false);
      return;
    }

    filtered.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'history-item' + (item.exists ? '' : ' missing');

      const top = document.createElement('div');
      top.className = 'history-item-top';

      const titleWrap = document.createElement('div');
      titleWrap.className = 'history-item-title-wrap';
      const badge = document.createElement('span');
      badge.className = `history-item-badge ${item.platform === 'ytm' ? 'ytm' : 'yt'}`;
      badge.textContent = item.platform === 'ytm' ? 'YTM' : 'YT';
      const titleEl = document.createElement('span');
      titleEl.className = 'history-item-title';
      titleEl.textContent = item.title || 'Без названия';
      titleEl.title = item.filepath || item.title || '';
      titleWrap.appendChild(badge);
      titleWrap.appendChild(titleEl);

      const timeEl = document.createElement('span');
      timeEl.className = 'history-item-time';
      const sz = formatHistorySize(item.size_bytes);
      timeEl.textContent = [sz, formatHistoryTime(item.ts)].filter(Boolean).join(' │ ');

      top.appendChild(titleWrap);
      top.appendChild(timeEl);

      const bottom = document.createElement('div');
      bottom.className = 'history-item-bottom';

      const meta = document.createElement('span');
      meta.className = 'history-item-meta';
      const metaParts = [];
      if (item.author) metaParts.push(item.author);
      if (item.format_label) metaParts.push(item.format_label);
      if (!item.exists) metaParts.push('файл перемещён');
      meta.textContent = metaParts.join(' │ ');

      const actions = document.createElement('div');
      actions.className = 'history-item-actions';

      if (item.exists) {
        const btnOpen = document.createElement('button');
        btnOpen.type = 'button';
        btnOpen.className = 'bracket-btn cyan';
        btnOpen.textContent = '[Открыть]';
        btnOpen.addEventListener('click', () => window.pywebview.api.open_file(item.filepath));

        const btnFolder = document.createElement('button');
        btnFolder.type = 'button';
        btnFolder.className = 'bracket-btn';
        btnFolder.textContent = '[Папка]';
        btnFolder.addEventListener('click', () => window.pywebview.api.open_folder(item.filepath));

        const btnCopy = document.createElement('button');
        btnCopy.type = 'button';
        btnCopy.className = 'bracket-btn';
        btnCopy.textContent = '[Копировать]';
        btnCopy.addEventListener('click', async () => {
          const r = await window.pywebview.api.copy_file_to_clipboard(item.filepath);
          showToast(
            r && r.success ? 'Файл скопирован в буфер обмена' : ((r && r.error) || 'Не удалось скопировать'),
            r && r.success ? 'ok' : 'err'
          );
        });

        actions.appendChild(btnOpen);
        actions.appendChild(btnFolder);
        actions.appendChild(btnCopy);
      } else {
        if (item.url) {
          const btnRedl = document.createElement('button');
          btnRedl.type = 'button';
          btnRedl.className = 'bracket-btn cyan';
          btnRedl.textContent = '[Скачать снова]';
          btnRedl.addEventListener('click', () => {
            el.urlInput.value = item.url;
            submitUrl(false, null);
          });
          actions.appendChild(btnRedl);
        }
        if (item.parent_exists && item.filepath) {
          const btnFolder = document.createElement('button');
          btnFolder.type = 'button';
          btnFolder.className = 'bracket-btn';
          btnFolder.textContent = '[Папка]';
          btnFolder.addEventListener('click', () => window.pywebview.api.open_folder(item.filepath));
          actions.appendChild(btnFolder);
        }
      }

      const btnDel = document.createElement('button');
      btnDel.type = 'button';
      btnDel.className = 'bracket-btn dim-text';
      btnDel.title = 'Удалить из истории';
      btnDel.textContent = '[×]';
      btnDel.addEventListener('click', async () => {
        const r = await window.pywebview.api.delete_history_entry(item.id);
        if (r && r.entries) {
          appState.historyEntries = r.entries;
          renderHistoryUI();
        }
      });
      actions.appendChild(btnDel);

      bottom.appendChild(meta);
      bottom.appendChild(actions);

      row.appendChild(top);
      row.appendChild(bottom);
      el.historyListContainer.appendChild(row);
    });

    scheduleWindowHeightSync(false);
  }

  if (el.historyFilters) {
    el.historyFilters.querySelectorAll('[data-filter]').forEach((btn) => {
      btn.addEventListener('click', () => {
        appState.historyFilter = btn.getAttribute('data-filter') || 'all';
        el.historyFilters.querySelectorAll('[data-filter]').forEach((b) => {
          b.classList.toggle('active', b === btn);
        });
        renderHistoryUI();
      });
    });
  }
  if (el.historySearchInput) {
    el.historySearchInput.addEventListener('input', () => {
      appState.historyQuery = el.historySearchInput.value || '';
      renderHistoryUI();
    });
  }
  if (el.btnHistoryClear) {
    el.btnHistoryClear.addEventListener('click', () => {
      showConfirmModal(
        'Очистить всю историю загрузок? Скачанные файлы на диске останутся нетронутыми.',
        async () => {
          await window.pywebview.api.clear_history();
          appState.historyEntries = [];
          renderHistoryUI();
          showToast('История загрузок очищена', 'info');
        },
        null,
        {
          title: 'ОЧИСТКА ИСТОРИИ',
          yesLabel: '[ Очистить ]',
          noLabel: '[ Отмена (Esc) ]',
        }
      );
    });
  }

  // Modals (Prompt & Confirm)
  function showTuiPrompt(title, hint, initialValue, showReset, onConfirm) {
    el.tuiPromptTitle.textContent = title;
    el.tuiPromptHint.textContent = hint;
    el.tuiPromptInput.value = initialValue || '';
    el.btnTuiPromptReset.classList.toggle('hidden', !showReset);
    appState.activePromptCallback = onConfirm;
    el.tuiPromptOverlay.classList.remove('hidden');
    setTimeout(() => { el.tuiPromptInput.focus(); el.tuiPromptInput.select(); }, 40);
  }
  function closeTuiPrompt() {
    el.tuiPromptOverlay.classList.add('hidden');
    appState.activePromptCallback = null;
  }
  el.btnTuiPromptOk.addEventListener('click', () => {
    const cb = appState.activePromptCallback;
    const val = el.tuiPromptInput.value.trim();
    closeTuiPrompt();
    if (cb) cb(val);
  });
  el.btnTuiPromptReset.addEventListener('click', () => {
    const cb = appState.activePromptCallback;
    closeTuiPrompt();
    if (cb) cb('D');
  });
  el.btnTuiPromptCancel.addEventListener('click', closeTuiPrompt);
  el.tuiPromptInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); el.btnTuiPromptOk.click(); }
    else if (e.key === 'Escape') { e.preventDefault(); closeTuiPrompt(); }
  });

  function showConfirmModal(msg, onYes, onNo, opts = {}) {
    if (el.tuiConfirmTitle) {
      el.tuiConfirmTitle.textContent = opts.title || 'ПОДТВЕРЖДЕНИЕ';
    }
    el.tuiConfirmMsg.textContent = msg;
    el.btnTuiConfirmYes.textContent = opts.yesLabel || '[ Отменить и начать новую ]';
    el.btnTuiConfirmNo.textContent = opts.noLabel || '[ Вернуться к текущей (Esc) ]';
    appState.activeConfirmYes = onYes;
    appState.activeConfirmNo = onNo;
    el.tuiConfirmOverlay.classList.remove('hidden');
  }
  function closeConfirmModal() {
    el.tuiConfirmOverlay.classList.add('hidden');
    appState.activeConfirmYes = null;
    appState.activeConfirmNo = null;
  }
  el.btnTuiConfirmYes.addEventListener('click', () => { const cb = appState.activeConfirmYes; closeConfirmModal(); if (cb) cb(); });
  el.btnTuiConfirmNo.addEventListener('click', () => { const cb = appState.activeConfirmNo; closeConfirmModal(); if (cb) cb(); });

  function updateToggleBtn(btn, isTrue) {
    if (!btn) return;
    btn.textContent = isTrue ? '[ ВКЛ ]' : '[ ВЫКЛ ]';
    btn.classList.toggle('off', !isTrue);
  }

  // --------------------------------------------------------------------------
  // Global Instant TUI Hotkeys (ignored while typing in inputs/textareas/modals)
  // --------------------------------------------------------------------------
  function isTypingInField() {
    const ae = document.activeElement;
    if (!ae) return false;
    if (ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT') return true;
    if (ae.tagName === 'INPUT') {
      const t = (ae.type || 'text').toLowerCase();
      return !['range', 'button', 'checkbox', 'radio', 'submit'].includes(t);
    }
    return false;
  }

  window.addEventListener('keydown', (e) => {
    if (!el.tuiPromptOverlay.classList.contains('hidden')) return;
    if (!el.tuiConfirmOverlay.classList.contains('hidden')) {
      if (e.key === 'Escape') { e.preventDefault(); el.btnTuiConfirmNo.click(); }
      return;
    }

    const active = getActiveScreen();
    if (!active) return;

    if (e.key === 'Escape') {
      if (appState.quickFolderInputOpen) {
        e.preventDefault();
        closeQuickFolderInput();
        return;
      }
      if (trimState.editing) {
        e.preventDefault();
        cancelTrimInlineEdit();
        return;
      }
      if (active !== el.screenInput) {
        e.preventDefault();
        goBack();
      }
      return;
    }

    if (isTypingInField()) return;

    const k = e.key;
    if (active === el.screenFormat && !(document.activeElement && document.activeElement.classList.contains('trim-handle'))) {
      if (k === 'ArrowDown') {
        e.preventDefault();
        const total = Object.keys(appState.optionsMap).length;
        if (appState.selectedOptionIdx < total) {
          appState.selectedOptionIdx++;
          highlightSelectedRow(appState.selectedOptionIdx);
        }
        return;
      } else if (k === 'ArrowUp') {
        e.preventDefault();
        if (appState.selectedOptionIdx > 1) {
          appState.selectedOptionIdx--;
          highlightSelectedRow(appState.selectedOptionIdx);
        }
        return;
      } else if (k === 'ArrowLeft') {
        if (stepSelectedRowChip(-1)) {
          e.preventDefault();
          return;
        }
      } else if (k === 'ArrowRight') {
        if (stepSelectedRowChip(1)) {
          e.preventDefault();
          return;
        }
      } else if (k === 'Enter' && !(document.activeElement && document.activeElement.tagName === 'BUTTON')) {
        e.preventDefault();
        chooseFormatIndex(appState.selectedOptionIdx);
        return;
      }
    }
    if (k === '0' && active !== el.screenInput) {
      e.preventDefault();
      goBack();
      return;
    }

    if (active === el.screenInput) {
      if (k === '1') { e.preventDefault(); showScreen(el.screenSettingsHub); }
      else if (k === '2') { e.preventDefault(); openQuickScreen(el.screenSettingsCookhook); }
      else if (k === '3') { e.preventDefault(); openQuickScreen(el.screenSettingsProxy); }
      else if (k === '4') { e.preventDefault(); chooseDirectory(); }
      else if (k === '5') { e.preventDefault(); showScreen(el.screenHistory); }
    } else if (active === el.screenComplete) {
      if (k === 'Enter') { e.preventDefault(); el.urlInput.value = ''; showScreen(el.screenInput); }
      else if (k.toLowerCase() === 'c') { e.preventDefault(); el.btnCopyFile.click(); }
    } else if (active === el.screenError) {
      if (k === 'Enter') { e.preventDefault(); el.urlInput.value = ''; showScreen(el.screenInput); }
    } else if (active === el.screenSettingsHub) {
      if (k === '1') showScreen(el.screenSettingsPostprocess);
      else if (k === '2') showScreen(el.screenSettingsDownload);
      else if (k === '3') showScreen(el.screenSettingsProxy);
      else if (k === '4') showScreen(el.screenSettingsCookhook);
      else if (k === '5') showScreen(el.screenSettingsWinint);
      else if (k === '6') showScreen(el.screenSettingsUpdates);
    } else if (active === el.screenSettingsPostprocess) {
      if (k === '1') togglePp('embed_thumbnail');
      else if (k === '2') togglePp('crop_music_cover');
      else if (k === '3') togglePp('embed_metadata');
      else if (k === '4') togglePp('download_subs');
      else if (k === '5') document.getElementById('row-pp-sub-langs').click();
    } else if (active === el.screenSettingsDownload) {
      if (k === '1') document.getElementById('row-dl-video-fmt').click();
      else if (k === '2') document.getElementById('row-dl-audio-codec').click();
      else if (k === '3') document.getElementById('row-dl-audio-fmt').click();
      else if (k === '4') document.getElementById('row-dl-mp3-quality').click();
      else if (k === '5') document.getElementById('row-dl-no-overwrites').click();
      else if (k === '6') document.getElementById('row-dl-fragments').click();
      else if (k === '7') document.getElementById('row-dl-tmpl-audio').click();
      else if (k === '8') document.getElementById('row-dl-tmpl-video').click();
      else if (k === '9') document.getElementById('row-dl-copy-clip').click();
      else if (k.toLowerCase() === 'a') {
        window.pywebview.api.cycle_auto_close_after_download().then(renderDownloadUI);
        if (el.sliderDlAutoClose) el.sliderDlAutoClose.focus();
      }
    } else if (active === el.screenSettingsTemplate) {
      if (['1', '2', '3', '4', '5'].includes(k)) {
        const rows = el.tmplPresetsList ? el.tmplPresetsList.querySelectorAll('.tmpl-preset-row') : [];
        const target = rows[parseInt(k, 10) - 1];
        if (target) target.click();
      }
    } else if (active === el.screenSettingsProxy) {
      if (k === '1') document.getElementById('row-px-toggle').click();
      else if (k === '2') document.getElementById('row-px-rotate').click();
      else if (k === '3') document.getElementById('row-px-region').click();
      else if (k === '4') document.getElementById('row-px-source').click();
      else if (k === '5') el.btnDirectYt.click();
      else if (k === '6') document.getElementById('row-px-sync').click();
      else if (k === '7') showScreen(el.screenSettingsCustomProxies);
      else if (k === '8') document.getElementById('row-px-shared').click();
      else if (k === '9') showScreen(el.screenSettingsProxyFilters);
      else if (k.toLowerCase() === 'p') showScreen(el.screenSettingsProxyProfiles);
      else if (k.toLowerCase() === 'c' && !el.rowPxCancelSync.classList.contains('hidden')) document.getElementById('row-px-cancel-sync').click();
    } else if (active === el.screenSettingsProxyFilters) {
      if (k === '1') document.getElementById('row-pxf-yt-ping').click();
      else if (k === '2') document.getElementById('row-pxf-ytm-ping').click();
      else if (k === '3') document.getElementById('row-pxf-exclude-host').click();
      else if (k === '4') document.getElementById('row-pxf-max-latency').click();
      else if (k === '5') document.getElementById('row-pxf-ytm-next').click();
      else if (k === '6') document.getElementById('row-pxf-ytm-song').click();
      else if (k === '7') document.getElementById('row-pxf-ytm-videoplayback').click();
      else if (k === '8') document.getElementById('row-pxf-ytm-region').click();
      else if (k === '9') document.getElementById('row-pxf-ytm-browse').click();
      else if (k.toLowerCase() === 'a') {
        const rSpeed = document.getElementById('row-pxf-measure-speed');
        if (rSpeed) rSpeed.click();
      }
      else if (k.toLowerCase() === 't' && el.btnPxfTest) el.btnPxfTest.click();
      else if (k.toLowerCase() === 'y' && el.btnPxfTestShared && !el.btnPxfTestShared.classList.contains('hidden')) el.btnPxfTestShared.click();
      else if (k.toLowerCase() === 's' && el.btnPxfSync) el.btnPxfSync.click();
      else if (k.toLowerCase() === 'r' && el.btnPxfReset) el.btnPxfReset.click();
    } else if (active === el.screenSettingsCookhook) {
      if (k === '1') document.getElementById('row-ck-extract').click();
      else if (k === '2') showScreen(el.screenSettingsBrowsers);
      else if (k === '3') showScreen(el.screenSettingsShortcuts);
      else if (k === '4') document.getElementById('row-ck-account').click();
      else if (k === '5') document.getElementById('row-ck-export').click();
    } else if (active === el.screenSettingsShortcuts) {
      if (k.toLowerCase() === 'a') el.btnShortcutsPatchAll.click();
      else if (k.toLowerCase() === 'r') el.btnShortcutsRestoreAll.click();
    } else if (active === el.screenSettingsBrowsers) {
      if (k.toLowerCase() === 'r') el.btnBrowsersRescan.click();
    } else if (active === el.screenSettingsWinint) {
      if (k === '1') document.getElementById('row-win-autostart').click();
      else if (k === '2') document.getElementById('row-win-ctx').click();
      else if (k === '3') document.getElementById('row-win-startmenu').click();
      else if (k === '4') document.getElementById('row-win-shortcut').click();
      else if (k === '5') document.getElementById('row-win-install-local').click();
      else if (k === '6') document.getElementById('row-win-full-reset').click();
    } else if (active === el.screenSettingsUpdates) {
      if (k === '1') document.getElementById('row-appupd-check').click();
      else if (k === '2') document.getElementById('row-appupd-update').click();
      else if (k === '3') document.getElementById('row-ytdlp-check').click();
      else if (k === '4') document.getElementById('row-ytdlp-update').click();
      else if (k === '5' && el.rowYtdlpRollback && !el.rowYtdlpRollback.classList.contains('hidden')) {
        el.rowYtdlpRollback.click();
      }
    }
  });
})();
