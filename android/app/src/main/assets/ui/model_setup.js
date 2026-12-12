(function () {
  'use strict';

  function $(sel) { return document.querySelector(sel); }

  function openConsole(path) {
    try { localStorage.setItem('hermes-locale', 'zh'); } catch (_) {}
    if (typeof window.hermesOpenConsole === 'function') window.hermesOpenConsole(path);
  }

  function openChat() {
    const tab = $('#tabs button[data-view="chat"]');
    if (tab) tab.click();
  }

  document.addEventListener('DOMContentLoaded', function () {
    const oauth = $('#ai-oauth');
    const models = $('#ai-models');
    const apiKey = $('#ai-apikey');
    const test = $('#ai-test');

    if (oauth) oauth.addEventListener('click', function () {
      openConsole('/?panel=settings');
    });
    if (models) models.addEventListener('click', function () {
      openConsole('/?panel=settings');
    });
    if (apiKey) apiKey.addEventListener('click', function () {
      openConsole('/?panel=settings');
    });
    if (test) test.addEventListener('click', openChat);
  });
})();
