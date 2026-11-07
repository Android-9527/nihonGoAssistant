<template>
  <section class="chat-page">
    <header class="chat-hero">
      <div class="chat-hero-text">
        <h1>{{ isEn() ? 'AI Study Assistant' : 'AI 学习助手' }}</h1>
        <p>
          {{
            isEn()
              ? 'Ask about grammar, tricky words, today’s progress, or how this app works.'
              : '问语法分解、易忘词、今日学习总结，或者问这个软件怎么用、怎么设置。'
          }}
        </p>
      </div>
      <button class="ghost-btn" :disabled="loading || !messages.length" @click="clearChat">
        {{ isEn() ? 'New chat' : '新对话' }}
      </button>
    </header>

    <p v-if="!isLoggedIn" class="guest-hint">
      {{
        isEn()
          ? 'You are not logged in: grammar / word lookup works, but learning progress and settings need login.'
          : '当前未登录：语法与单词查询可用，学习总结和设置需要登录后才能用。'
      }}
      <router-link to="/login" class="login-link">{{ isEn() ? 'Log in' : '去登录' }}</router-link>
    </p>

    <div class="message-list">
      <article v-if="!messages.length" class="welcome-card">
        <h2>{{ isEn() ? 'What can I do?' : '我可以帮你做什么？' }}</h2>
        <ul>
          <li>{{ isEn() ? 'Break down a Japanese sentence and match textbook grammar.' : '拆一句日语的语法，并匹配课本语法点。' }}</li>
          <li>{{ isEn() ? 'Search words and grammar in the textbook by keyword.' : '按关键词检索课本里的单词和语法。' }}</li>
          <li>{{ isEn() ? 'Summarise today’s reviews and list your weakest words.' : '总结今天的复习情况，列出最容易忘的词。' }}</li>
          <li>{{ isEn() ? 'Explain app features and adjust settings with confirmation.' : '解释软件功能，并在你确认后调整设置。' }}</li>
        </ul>
      </article>

      <div v-for="msg in messages" :key="msg.id" class="message-row" :class="msg.role">
        <div class="bubble">
          <div class="bubble-text" v-html="formatText(msg.text)"></div>

          <div v-if="msg.tools && msg.tools.length" class="tool-line">
            <span v-for="tool in msg.tools" :key="tool" class="tool-chip">{{ toolLabel(tool) }}</span>
          </div>

          <div v-for="(card, ci) in msg.cards || []" :key="ci" class="result-card">
            <!-- 课本语法卡片 -->
            <template v-if="card.type === 'grammar'">
              <div class="card-title">{{ isEn() ? 'Textbook grammar' : '课本语法匹配' }}</div>
              <article
                v-for="(item, gi) in card.items"
                :key="gi"
                class="grammar-item"
                @click="openGrammar(item)"
              >
                <div class="grammar-head">
                  {{ isEn() ? `Ch.${item.chapter} · Grammar ${item.grammar_id}` : `第${item.chapter}章 · Grammar ${item.grammar_id}` }}
                </div>
                <div class="grammar-template">{{ pickText(item.template, item.template_en) }}</div>
                <div class="grammar-explain">{{ pickText(item.explanation, item.explanation_en) }}</div>
              </article>
            </template>

            <!-- 单词卡片 -->
            <template v-else-if="card.type === 'word'">
              <div class="card-title">{{ isEn() ? 'Textbook words' : '课本单词' }}</div>
              <article
                v-for="(item, wi) in card.items"
                :key="wi"
                class="word-item"
                @click="openWord(item)"
              >
                <div class="word-main">
                  <span class="word-kana">{{ item.kana }}</span>
                  <span v-if="item.kanji && item.kanji !== '/'" class="word-kanji">{{ item.kanji }}</span>
                </div>
                <div class="word-meaning">{{ pickText(item.chinese, item.english) }}</div>
                <div class="word-chapter">{{ isEn() ? `Ch.${item.chapter}` : `第${item.chapter}章` }}</div>
              </article>
            </template>

            <!-- 今日总结 -->
            <template v-else-if="card.type === 'summary'">
              <div class="card-title">{{ isEn() ? 'Today’s summary' : '今日学习总结' }}</div>
              <div class="stat-grid">
                <div class="stat">
                  <div class="stat-value">{{ card.data.reviewed_today }}</div>
                  <div class="stat-label">{{ isEn() ? 'Reviewed today' : '今天已复习' }}</div>
                </div>
                <div class="stat">
                  <div class="stat-value">{{ card.data.due_count }}</div>
                  <div class="stat-label">{{ isEn() ? 'Due now' : '今日到期' }}</div>
                </div>
                <div class="stat">
                  <div class="stat-value">{{ card.data.total_words }}</div>
                  <div class="stat-label">{{ isEn() ? 'In wordbook' : '词本总数' }}</div>
                </div>
              </div>
            </template>

            <!-- 设置读取 -->
            <template v-else-if="card.type === 'settings'">
              <div class="card-title">{{ isEn() ? 'Wordbook settings' : '单词本设置' }}</div>
              <div class="stat-grid">
                <div class="stat">
                  <div class="stat-value">{{ card.data.daily_word_limit }}</div>
                  <div class="stat-label">{{ isEn() ? 'Words per day' : '每日背单词' }}</div>
                </div>
                <div class="stat">
                  <div class="stat-value">{{ card.data.due_count }}</div>
                  <div class="stat-label">{{ isEn() ? 'Due now' : '今日到期' }}</div>
                </div>
              </div>
            </template>

            <!-- 待确认的写操作 -->
            <template v-else-if="card.type === 'confirm_limit'">
              <div class="card-title">{{ isEn() ? 'Confirm change' : '待确认的修改' }}</div>
              <p class="confirm-text">
                {{
                  isEn()
                    ? `Set “words per day” to ${card.value}? Nothing is saved until you confirm.`
                    : `要把「每日背单词数量」改成 ${card.value} 吗？你确认之前不会写入。`
                }}
              </p>
              <div v-if="msg.confirmState === 'done'" class="confirm-done">
                {{ isEn() ? 'Saved.' : '已保存。' }}
              </div>
              <div v-else-if="msg.confirmState === 'cancelled'" class="confirm-done">
                {{ isEn() ? 'Cancelled, nothing changed.' : '已取消，未做修改。' }}
              </div>
              <div v-else class="confirm-actions">
                <button class="action-btn" :disabled="msg.confirmState === 'saving'" @click="confirmLimit(msg)">
                  {{ msg.confirmState === 'saving' ? (isEn() ? 'Saving...' : '保存中...') : (isEn() ? 'Confirm' : '确认修改') }}
                </button>
                <button class="ghost-btn" :disabled="msg.confirmState === 'saving'" @click="cancelLimit(msg)">
                  {{ isEn() ? 'Cancel' : '取消' }}
                </button>
              </div>
            </template>
          </div>
        </div>
      </div>

      <div v-if="loading && !firstToken" class="typing-line">{{ isEn() ? 'Assistant is thinking...' : '助手正在思考…' }}</div>
    </div>

    <!-- 底部固定输入区：快捷模板 + 输入框 + 提示，滚动时不动 -->
    <div class="chat-dock">
      <div class="dock-inner">
        <p v-if="error" class="chat-error">{{ error }}</p>

        <div class="prompt-row">
          <button
            v-for="prompt in quickPrompts"
            :key="prompt.label"
            class="prompt-chip"
            @click="usePrompt(prompt.text)"
          >
            {{ prompt.label }}
          </button>
        </div>

        <form class="composer" @submit.prevent="send">
          <textarea
            v-model="input"
            class="composer-input"
            rows="2"
            :placeholder="isEn() ? 'Type a sentence or a question…' : '输入一句日语，或者直接提问…'"
            @keydown.enter.exact.prevent="send"
          ></textarea>
          <button type="submit" class="action-btn send-btn" :disabled="loading || !input.trim()">
            {{ loading ? (isEn() ? 'Sending...' : '发送中...') : (isEn() ? 'Send' : '发送') }}
          </button>
        </form>

        <p class="composer-hint">
          {{ isEn() ? 'Enter to send, Shift+Enter for a new line. Answers are based on textbook data.' : '回车发送，Shift+回车换行。回答基于课本数据，查不到会直说。' }}
        </p>
      </div>
    </div>
  </section>
</template>

<script>
import userStore from '../store/user';
import languageStore from '../store/language';

export default {
  data() {
    return {
      messages: [],
      input: '',
      loading: false,
      error: '',
      seq: 0,
      firstToken: false, // 是否已收到第一个字，用于隐藏“正在思考”
      scrollRaf: 0,
    };
  },
  computed: {
    isLoggedIn() {
      return userStore.isLoggedIn.value;
    },
    quickPrompts() {
      if (this.isEn()) {
        return [
          { label: 'Grammar breakdown', text: 'Break down this sentence: 私は毎日日本語を勉強します。' },
          { label: 'Today’s summary', text: 'Summarise my study progress today.' },
          { label: 'Weak words', text: 'Which words am I most likely to forget?' },
          { label: 'App features', text: 'What can this app do?' },
        ];
      }
      return [
        { label: '语法分解', text: '帮我分析这句话的语法：私は毎日日本語を勉強します。' },
        { label: '今日总结', text: '总结一下我今天的学习情况' },
        { label: '易忘词', text: '哪些单词我最容易忘？' },
        { label: '软件功能', text: '这个软件有哪些功能？' },
      ];
    },
  },
  methods: {
    isEn() {
      return languageStore.isEn();
    },
    pickText(zh, en) {
      return languageStore.pickText(zh, en);
    },
    // 轻量 Markdown 渲染：只处理标题、加粗、列表，先转义 HTML 再替换，避免 XSS
    formatText(text) {
      const escapeHtml = (raw) =>
        String(raw || '')
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;');
      const bolded = escapeHtml(text)
        .replace(/`([^`]+)`/g, '<code>$1</code>')
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>');
      return bolded
        .split('\n')
        .map((line) => {
          const trimmed = line.trim();
          if (!trimmed) return '<div class="md-gap"></div>';
          if (/^(---+|\*\*\*+)$/.test(trimmed)) return '<div class="md-hr"></div>';
          if (/^#{1,4}\s+/.test(trimmed)) {
            return `<div class="md-h">${trimmed.replace(/^#{1,4}\s+/, '')}</div>`;
          }
          if (/^[-*]\s+/.test(trimmed)) {
            return `<div class="md-li">• ${trimmed.replace(/^[-*]\s+/, '')}</div>`;
          }
          return `<div class="md-p">${trimmed}</div>`;
        })
        .join('');
    },
    nextId() {
      this.seq += 1;
      return this.seq;
    },
    usePrompt(text) {
      this.input = text;
    },
    clearChat() {
      this.messages = [];
      this.error = '';
    },
    toolLabel(name) {
      const zh = {
        analyze_sentence: '语法分析',
        search_grammar: '课本语法',
        search_word: '课本单词',
        today_summary: '学习数据',
        get_settings: '读取设置',
        set_daily_limit: '设置提案',
      };
      const en = {
        analyze_sentence: 'Grammar analysis',
        search_grammar: 'Textbook grammar',
        search_word: 'Textbook words',
        today_summary: 'Study data',
        get_settings: 'Read settings',
        set_daily_limit: 'Settings proposal',
      };
      return (this.isEn() ? en : zh)[name] || name;
    },
    async send() {
      const text = this.input.trim();
      if (!text || this.loading) return;

      // 只带最近 8 条历史，避免请求越来越重
      const history = this.messages
        .slice(-8)
        .map((msg) => ({ role: msg.role === 'bot' ? 'model' : 'user', text: msg.text }));

      this.messages.push({ id: this.nextId(), role: 'user', text });
      this.input = '';
      this.error = '';
      this.loading = true;
      this.firstToken = false;

      try {
        const response = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', ...userStore.authHeaders() },
          body: JSON.stringify({ message: text, history, stream: true }),
        });
        if (!response.ok) {
          let data = {};
          try {
            data = await response.json();
          } catch (err) {
            data = {};
          }
          throw new Error(data.error || (this.isEn() ? 'Request failed' : '请求失败'));
        }

        // 先把空的助手气泡放进来，后面按 SSE 事件往里填
        this.messages.push({
          id: this.nextId(),
          role: 'bot',
          text: '',
          tools: [],
          cards: [],
          action: null,
          confirmState: '',
        });
        // 取数组里的响应式代理再改，否则直接改原始对象不会触发视图更新
        const botMsg = this.messages[this.messages.length - 1];
        await this.readStream(response, botMsg);
      } catch (err) {
        this.error = err.message || (this.isEn() ? 'Request failed' : '请求失败');
      } finally {
        this.loading = false;
      }
    },
    // 读取 SSE：后端按 data: {json}\n\n 推送 delta / tool / done / error
    async readStream(response, msg) {
      if (!response.body) throw new Error(this.isEn() ? 'Streaming unsupported' : '当前浏览器不支持流式输出');
      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';

      const handleFrame = (frame) => {
        const dataText = frame
          .split('\n')
          .filter((line) => line.startsWith('data:'))
          .map((line) => line.slice(5).trim())
          .join('');
        if (!dataText) return;
        let event;
        try {
          event = JSON.parse(dataText);
        } catch (err) {
          return;
        }
        if (event.type === 'delta' && event.text) {
          this.firstToken = true;
          msg.text += event.text;
          this.scrollIfNearBottom();
        } else if (event.type === 'tool' && event.name) {
          if (!msg.tools.includes(event.name)) msg.tools.push(event.name);
        } else if (event.type === 'done') {
          msg.cards = event.cards || [];
          msg.action = event.action || null;
          if (!msg.text) msg.text = event.reply || '';
        } else if (event.type === 'error') {
          throw new Error(event.message || (this.isEn() ? 'Request failed' : '请求失败'));
        }
      };

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split('\n\n');
        buffer = frames.pop();
        for (const frame of frames) handleFrame(frame);
      }
      if (buffer.trim()) handleFrame(buffer);
    },
    // 只当用户本来就在底部时才跟随滚动，避免打断往上翻看
    scrollIfNearBottom() {
      const doc = document.scrollingElement || document.documentElement;
      const nearBottom = doc.scrollHeight - doc.scrollTop - window.innerHeight < 160;
      if (!nearBottom || this.scrollRaf) return;
      this.scrollRaf = requestAnimationFrame(() => {
        this.scrollRaf = 0;
        window.scrollTo(0, doc.scrollHeight);
      });
    },
    pushBot(text) {
      this.messages.push({ id: this.nextId(), role: 'bot', text, tools: [], cards: [], confirmState: '' });
    },
    async confirmLimit(msg) {
      if (!msg.action || msg.confirmState === 'saving') return;
      msg.confirmState = 'saving';
      this.error = '';
      try {
        const response = await fetch('/api/wordbook/settings', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json', ...userStore.authHeaders() },
          body: JSON.stringify({ daily_word_limit: msg.action.value }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || '保存失败');
        msg.confirmState = 'done';
        this.pushBot(
          this.isEn()
            ? `Done: words per day is now ${data.daily_word_limit}.`
            : `已经改好了：每日背单词数量现在是 ${data.daily_word_limit}。`
        );
      } catch (err) {
        msg.confirmState = 'error';
        this.error = err.message || (this.isEn() ? 'Failed to save' : '保存失败');
      }
    },
    cancelLimit(msg) {
      msg.confirmState = 'cancelled';
    },
    openGrammar(item) {
      if (!item || item.grammar_id == null) return;
      this.$router.push({
        path: `/grammar/${item.grammar_id}`,
        query: item.chapter != null ? { chapter: String(item.chapter) } : {},
      });
    },
    openWord(item) {
      if (!item || item.word_id == null) return;
      this.$router.push(`/word/${item.word_id}`);
    },
  },
};
</script>

<style scoped>
.chat-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
  /* 给底部固定输入区留出空间，避免最后一条消息被遮挡 */
  padding-bottom: 210px;
}

.chat-hero {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  background: linear-gradient(135deg, #e0f2fe, #eef2ff 55%, #ecfdf5);
  border: 1px solid #cbd5e1;
  border-radius: 16px;
  padding: 18px 20px;
}

.chat-hero-text h1 {
  margin: 0;
  font-size: 22px;
  color: #0f172a;
}

.chat-hero-text p {
  margin: 6px 0 0;
  color: #334155;
  font-size: 14px;
}

.guest-hint {
  margin: 0;
  padding: 10px 14px;
  border-radius: 10px;
  background: #fef9c3;
  border: 1px solid #fde68a;
  color: #713f12;
  font-size: 13px;
}

.login-link {
  margin-left: 8px;
  color: #0f766e;
  font-weight: 600;
}

/* 固定在视口底部，滚动时输入框和快捷模板不移动 */
.chat-dock {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 30;
  /* 与全局页面底色一致，避免滚动内容透出来 */
  background: #f4f7fb;
  border-top: 1px solid #e2e8f0;
  box-shadow: 0 -6px 20px rgba(15, 23, 42, 0.06);
  padding: 10px 20px calc(10px + env(safe-area-inset-bottom));
}

/* 与全局 .content 同宽同内边距，保证和上方消息左右对齐 */
.dock-inner {
  width: min(1100px, 100%);
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.prompt-row {
  display: flex;
  gap: 8px;
  /* 窄屏保持一行，可横向滑动，保证底栏高度稳定 */
  flex-wrap: nowrap;
  overflow-x: auto;
  scrollbar-width: none;
  padding-bottom: 2px;
}

.prompt-row::-webkit-scrollbar {
  display: none;
}

.prompt-chip {
  flex: 0 0 auto;
  border: 1px solid #cbd5e1;
  background: #ffffff;
  color: #0f172a;
  border-radius: 999px;
  padding: 6px 14px;
  font-size: 13px;
  cursor: pointer;
  transition: 0.15s ease;
}

.prompt-chip:hover {
  border-color: #0f766e;
  color: #0f766e;
}

.message-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 220px;
}

.welcome-card {
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 14px;
  padding: 18px;
}

.welcome-card h2 {
  margin: 0 0 10px;
  font-size: 16px;
  color: #0f172a;
}

.welcome-card ul {
  margin: 0;
  padding-left: 20px;
  color: #475569;
  font-size: 14px;
  line-height: 1.8;
}

.message-row {
  display: flex;
}

.message-row.user {
  justify-content: flex-end;
}

.bubble {
  max-width: min(760px, 92%);
  padding: 12px 14px;
  border-radius: 14px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04);
}

.message-row.user .bubble {
  background: #0f766e;
  border-color: #0f766e;
  color: #ffffff;
}

.bubble-text {
  margin: 0;
  line-height: 1.7;
  font-size: 14px;
  word-break: break-word;
}

/* v-html 渲染的内容要用 :deep 才能命中 scoped 样式 */
.bubble-text :deep(.md-h) {
  margin: 8px 0 4px;
  font-size: 14px;
  font-weight: 700;
  color: #0f766e;
}

.bubble-text :deep(.md-li) {
  padding-left: 14px;
}

.bubble-text :deep(.md-gap) {
  height: 6px;
}

.bubble-text :deep(.md-hr) {
  height: 1px;
  margin: 10px 0;
  background: #e2e8f0;
}

.bubble-text :deep(code) {
  background: #f1f5f9;
  border-radius: 4px;
  padding: 1px 5px;
  font-size: 13px;
}

.message-row.user .bubble-text {
  color: #ffffff;
}

.message-row.user .bubble-text :deep(.md-h) {
  color: #ffffff;
}

.tool-line {
  margin-top: 10px;
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.tool-chip {
  background: #f0fdfa;
  color: #0f766e;
  border: 1px solid #99f6e4;
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 12px;
}

.result-card {
  margin-top: 10px;
  padding: 12px;
  border-radius: 12px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.card-title {
  font-size: 12px;
  font-weight: 700;
  color: #0f766e;
  letter-spacing: 0.02em;
  margin-bottom: 8px;
}

.grammar-item {
  padding: 8px 10px;
  border-radius: 10px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  margin-bottom: 8px;
  cursor: pointer;
  transition: 0.15s ease;
}

.grammar-item:hover {
  border-color: #0f766e;
}

.grammar-item:last-child {
  margin-bottom: 0;
}

.grammar-head {
  font-size: 12px;
  color: #0369a1;
  font-weight: 600;
}

.grammar-template {
  margin-top: 4px;
  font-size: 15px;
  color: #0f172a;
  font-weight: 600;
}

.grammar-explain {
  margin-top: 4px;
  font-size: 13px;
  color: #475569;
  line-height: 1.6;
}

.word-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: 10px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  margin-bottom: 8px;
  cursor: pointer;
}

.word-item:hover {
  border-color: #0f766e;
}

.word-item:last-child {
  margin-bottom: 0;
}

.word-main {
  display: flex;
  flex-direction: column;
  min-width: 90px;
}

.word-kana {
  font-size: 15px;
  font-weight: 700;
  color: #0f766e;
}

.word-kanji {
  font-size: 13px;
  color: #334155;
}

.word-meaning {
  flex: 1;
  font-size: 13px;
  color: #475569;
}

.word-chapter {
  font-size: 12px;
  color: #64748b;
}

.stat-grid {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.stat {
  flex: 1 1 110px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  padding: 10px;
  text-align: center;
}

.stat-value {
  font-size: 20px;
  font-weight: 700;
  color: #0f766e;
}

.stat-label {
  margin-top: 2px;
  font-size: 12px;
  color: #64748b;
}

.confirm-text {
  margin: 0 0 10px;
  font-size: 13px;
  color: #334155;
}

.confirm-actions {
  display: flex;
  gap: 8px;
}

.confirm-done {
  font-size: 13px;
  color: #0f766e;
  font-weight: 600;
}

.typing-line {
  align-self: flex-start;
  font-size: 13px;
  color: #64748b;
}

.chat-error {
  margin: 0;
  padding: 10px 14px;
  border-radius: 10px;
  background: #fef2f2;
  border: 1px solid #fecaca;
  color: #b91c1c;
  font-size: 13px;
}

.composer {
  display: flex;
  gap: 10px;
  align-items: flex-end;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 14px;
  padding: 12px;
}

.composer-input {
  flex: 1;
  resize: vertical;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  padding: 10px 12px;
  font-size: 14px;
  font-family: inherit;
  line-height: 1.6;
  outline: none;
}

.composer-input:focus {
  border-color: #0f766e;
}

.action-btn {
  border: none;
  background: #0f766e;
  color: #ffffff;
  border-radius: 10px;
  padding: 10px 18px;
  font-size: 14px;
  font-weight: 600;
  cursor: pointer;
}

.action-btn:disabled {
  background: #cbd5e1;
  cursor: not-allowed;
}

.ghost-btn {
  border: 1px solid #cbd5e1;
  background: #ffffff;
  color: #334155;
  border-radius: 10px;
  padding: 8px 14px;
  font-size: 13px;
  cursor: pointer;
}

.ghost-btn:disabled {
  color: #94a3b8;
  cursor: not-allowed;
}

.send-btn {
  min-width: 92px;
}

.composer-hint {
  margin: 0;
  font-size: 12px;
  color: #94a3b8;
}

@media (max-width: 640px) {
  .chat-page {
    padding-bottom: 250px;
  }

  .chat-dock {
    padding: 8px 12px calc(8px + env(safe-area-inset-bottom));
  }

  .composer {
    flex-direction: column;
    align-items: stretch;
  }

  .send-btn {
    width: 100%;
  }
}
</style>
