/* card.html 的编辑器脚本。
   两个用途：
     1. 你在浏览器里直接打开 card.html 时，可以改字、点图换地址、导图
     2. 工作台把这张页面塞进 iframe 后，通过 window.__card 读写内容

   工作台自己的截图走 Playwright，不依赖这里的导出函数；
   导出函数只是留给"手动打开文件"这条退路。

   注意：本文件由模板以变量方式注入，不经过 Jinja 解析，所以大括号可以随便写。 */

(function () {
    'use strict';

    var TEXT_SEL = '[data-emit]';

    // --- 1. 可编辑 ---
    document.querySelectorAll(TEXT_SEL).forEach(function (el) {
        el.setAttribute('contenteditable', 'true');
        el.setAttribute('spellcheck', 'false');
        // 粘贴一律降级为纯文本，避免带进外来样式和标签
        el.addEventListener('paste', function (e) {
            e.preventDefault();
            var t = (e.clipboardData || window.clipboardData).getData('text/plain');
            document.execCommand('insertText', false, t);
        });
        // 这些字段都是单段短文本（正文预算 ≤140 字），而模板里的容器没有
        // white-space: pre-wrap —— 回车敲出来的换行本来就看不见，回传时还会被
        // innerText 塌成空格。与其让它静默丢失，不如根本不让敲进去。
        el.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); }
        });
    });

    // --- 2. 点图换地址 ---
    document.querySelectorAll('img[data-slot]').forEach(function (img) {
        img.style.cursor = 'pointer';
        img.title = '点击更换图片地址';
        img.addEventListener('click', function () {
            var u = window.prompt('新的图片地址（相对路径或 http(s) 链接）：', img.getAttribute('src'));
            if (u) { img.setAttribute('src', u); }
        });
    });

    // --- 3. 与工作台通信 ---
    function byPath(obj, path) {
        return path.split('.').reduce(function (o, k) {
            if (o === undefined || o === null) { return undefined; }
            return o[k];
        }, obj);
    }

    function setByPath(obj, path, value) {
        var keys = path.split('.');
        var last = keys.pop();
        var cur = obj;
        for (var i = 0; i < keys.length; i++) {
            var k = keys[i];
            if (cur[k] === undefined || cur[k] === null || typeof cur[k] !== 'object') {
                cur[k] = /^\d+$/.test(keys[i + 1]) ? [] : {};
            }
            cur = cur[k];
        }
        cur[last] = value;
    }

    window.__card = {
        /* 把页面上的文字和图片地址收成一个 patch */
        collect: function () {
            var texts = {};
            document.querySelectorAll(TEXT_SEL).forEach(function (el) {
                texts[el.getAttribute('data-emit')] = (el.innerText || '').trim();
            });
            var images = {};
            document.querySelectorAll('img[data-slot]').forEach(function (el) {
                images[el.getAttribute('data-slot')] = el.getAttribute('src');
            });
            return { texts: texts, images: images };
        },

        /* 把补丁写回页面 */
        apply: function (patch) {
            if (patch && patch.texts) {
                Object.keys(patch.texts).forEach(function (p) {
                    var el = document.querySelector('[data-emit="' + p + '"]');
                    if (el) { el.innerText = patch.texts[p]; }
                });
            }
            if (patch && patch.images) {
                Object.keys(patch.images).forEach(function (p) {
                    var el = document.querySelector('img[data-slot="' + p + '"]');
                    if (el) { el.setAttribute('src', patch.images[p]); }
                });
            }
        },

        /* 溢出自查：哪些元素撑破了容器。工作台也会自己量一遍，这里只是方便手动查看 */
        overflow: function () {
            var bad = [];
            document.querySelectorAll('.slide').forEach(function (s, i) {
                if (s.scrollHeight > s.clientHeight + 1) {
                    bad.push({ slide: i + 1, kind: 'slide', over: s.scrollHeight - s.clientHeight });
                }
                s.querySelectorAll('[data-emit], p, .story-text-box').forEach(function (el) {
                    if (el.scrollHeight > el.clientHeight + 1) {
                        bad.push({
                            slide: i + 1,
                            kind: el.getAttribute('data-emit') || el.className,
                            over: el.scrollHeight - el.clientHeight
                        });
                    }
                });
            });
            return bad;
        },

        /* 由模板注入的槽位清单，工作台用它核对 */
        slots: window.__SLOTS__ || [],

        _byPath: byPath,
        _setByPath: setByPath
    };

    // --- 4. 导出 HTML（手动模式） ---
    window.exportHTML = function () {
        var html = '<!DOCTYPE html>\n' + document.documentElement.outerHTML;
        var blob = new Blob([html], { type: 'text/html;charset=utf-8' });
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = (document.title || 'brand-card') + '.html';
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    };

    // --- 5. 导出图片（手动模式） ---
    // html2canvas 按需加载：正常渲染不走这里，没必要让页面加载时就依赖 CDN。
    window.exportImages = function () {
        var run = function () {
            var bar = document.getElementById('toolbar');
            var slides = Array.prototype.slice.call(document.querySelectorAll('.slide'));
            if (bar) { bar.style.display = 'none'; }
            var name = (document.title || 'card').replace(/[\\/:*?"<>|]/g, '_');
            var scale = 2;
            slides.reduce(function (chain, slide, i) {
                return chain.then(function () {
                    return html2canvas(slide, {
                        scale: scale,
                        useCORS: true,
                        backgroundColor: getComputedStyle(document.documentElement)
                            .getPropertyValue('--bg-color').trim() || '#F5F5F5'
                    }).then(function (canvas) {
                        var a = document.createElement('a');
                        a.href = canvas.toDataURL('image/png');
                        a.download = name + '_第' + (i + 1) + '页.png';
                        a.click();
                    });
                }).then(function () { return new Promise(function (r) { setTimeout(r, 500); }); });
            }, Promise.resolve()).then(function () {
                if (bar) { bar.style.display = ''; }
            });
        };

        if (typeof html2canvas === 'undefined') {
            var s = document.createElement('script');
            s.src = 'https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js';
            s.onload = run;
            s.onerror = function () { alert('html2canvas 加载失败（需要联网）。用 snot.py 或工作台导图不依赖它。'); };
            document.head.appendChild(s);
        } else {
            run();
        }
    };
})();
