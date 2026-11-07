<template>
  <section class="page-wrap">
    <header class="head">
      <h1>{{ isEn() ? 'My Wordbook' : '我的单词本' }}</h1>
      <p>{{ isEn() ? 'Search to add words, then review them anytime.' : '搜索添加单词，随时复习。' }}</p>
    </header>

    <div class="search-box">
      <form class="search-form" @submit.prevent="doSearch">
        <input v-model="keyword" type="text" :placeholder="isEn() ? 'Search kana / kanji / meaning...' : '搜索单词（假名/汉字/释义）...'" />
        <button type="submit" class="btn-primary">{{ isEn() ? 'Search' : '检索' }}</button>
      </form>

      <!-- 每日背单词数量：同时是每次复习推送的词数上限 -->
      <div class="review-setting">
        <div class="setting-text">
          <span class="setting-label">{{ isEn() ? 'Words per day' : '每日背单词数量' }}</span>
          <span class="setting-sub">
            {{ isEn() ? `Due today: ${dueCount} · this session: ${plannedCount}` : `今日到期 ${dueCount} 个 · 本次推送 ${plannedCount} 个` }}
          </span>
        </div>
        <div class="setting-ops">
          <input v-model.number="dailyLimit" class="limit-input" type="number" min="1" max="100" :aria-label="isEn() ? 'Words per day' : '每日背单词数量'" />
          <button type="button" class="btn-save" :disabled="savingLimit" @click="saveLimit">
            {{ savingLimit ? (isEn() ? 'Saving…' : '保存中…') : (isEn() ? 'Save' : '保存') }}
          </button>
          <span v-if="limitHint" class="limit-hint">{{ limitHint }}</span>
        </div>
      </div>

      <div class="tool-actions">
        <button class="btn-green" :disabled="!words.length" @click="goReview">
          {{ isEn() ? `Review (${plannedCount})` : `开始复习 (${plannedCount})` }}
        </button>
        <button class="btn-blue" @click="goSelect">{{ isEn() ? 'Select words' : '去选词' }}</button>
      </div>
    </div>

    <div v-if="searching" class="search-results">
      <div class="sub-title">{{ isEn() ? `Results (${searchResults.length})` : `检索结果（${searchResults.length}）` }}</div>
      <div v-if="!searchResults.length" class="empty">{{ isEn() ? 'No matching words.' : '没有找到匹配的单词' }}</div>
      <div v-for="w in searchResults" :key="'s' + w.id" class="word-row">
        <div class="word-main">
          <span class="w-kana">{{ w.kana }}</span>
          <span v-if="w.kanji && w.kanji !== '/'" class="w-kanji">{{ w.kanji }}</span>
          <span class="w-ch">{{ isEn() ? `Ch.${w.chapter} · ` : `第${w.chapter}章 · ` }}{{ pickText(w.chinese, w.english) }}</span>
        </div>
        <div class="word-ops">
          <button class="icon-btn" type="button" @click="speak(w)" title="发音">🔊</button>
          <button v-if="!savedIds.has(w.id)" class="btn-add" type="button" @click="addWord(w)">{{ isEn() ? 'Add' : '加入' }}</button>
          <span v-else class="tag-added">{{ isEn() ? 'Added' : '已加入' }}</span>
        </div>
      </div>
    </div>
  </section>
</template>

<script>
import { authHeaders } from '../store/user';
import { speakJapanese } from '../utils/speech';
import languageStore from '../store/language';

export default {
  data() {
    return {
      loading: true,
      words: [],
      savedIds: new Set(),
      keyword: '',
      searching: false,
      searchResults: [],
      // 每日背单词数量（= 每次复习推送的词数上限），与后端 users.daily_word_limit 同步
      dailyLimit: 30,
      // 已保存到服务端的数量：只有它才决定真正推送多少，输入框改动在保存前不影响
      savedLimit: 30,
      dueCount: 0,
      savingLimit: false,
      limitHint: '',
    };
  },
  computed: {
    // 本次复习实际会推送的词数：今日到期数与已保存的每日上限取小
    plannedCount() {
      return Math.min(this.dueCount, Number(this.savedLimit) || 0);
    },
  },
  methods: {
    isEn() {
      return languageStore.isEn();
    },
    pickText(zh, en) {
      return languageStore.pickText(zh, en);
    },
    async loadWordbook() {
      try {
        const res = await fetch('/api/wordbook', { headers: authHeaders() });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || '加载失败');
        this.words = data;
        this.savedIds = new Set(data.map((w) => w.id));
      } catch (error) {
        this.errorText = error.message || '加载单词本失败';
      } finally {
        this.loading = false;
      }
    },
    async loadSettings() {
      try {
        const res = await fetch('/api/wordbook/settings', { headers: authHeaders() });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || '加载设置失败');
        this.dailyLimit = data.daily_word_limit || 30;
        this.savedLimit = this.dailyLimit;
        this.dueCount = data.due_count || 0;
      } catch (error) {
        // 设置读取失败不阻塞单词本加载，沿用默认值
      }
    },
    async saveLimit() {
      const value = Number(this.dailyLimit);
      if (!Number.isInteger(value) || value < 1 || value > 100) {
        this.limitHint = this.isEn() ? 'Enter 1-100' : '请输入 1-100 的整数';
        return;
      }
      this.savingLimit = true;
      this.limitHint = '';
      try {
        const res = await fetch('/api/wordbook/settings', {
          method: 'PUT',
          headers: { ...authHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ daily_word_limit: value }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || '保存失败');
        this.dailyLimit = data.daily_word_limit;
        this.savedLimit = data.daily_word_limit;
        this.limitHint = this.isEn() ? 'Saved' : '已保存';
      } catch (error) {
        this.limitHint = error.message || '保存失败';
      } finally {
        this.savingLimit = false;
      }
    },
    async doSearch() {
      const kw = this.keyword.trim();
      if (!kw) {
        this.searching = false;
        this.searchResults = [];
        return;
      }
      this.searching = true;
      try {
        const res = await fetch(`/api/words?search=${encodeURIComponent(kw)}`);
        const data = await res.json();
        this.searchResults = data;
      } catch (error) {
        this.searchResults = [];
      }
    },
    async addWord(w) {
      try {
        const res = await fetch('/api/wordbook', {
          method: 'POST',
          headers: { ...authHeaders(), 'Content-Type': 'application/json' },
          body: JSON.stringify({ word_id: w.id }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || '添加失败');
        this.savedIds.add(w.id);
        if (!this.words.some((x) => x.id === w.id)) {
          this.words.push(w);
          // 新词入表即为 mastery=0、今天到期，今日待复习数 +1
          this.dueCount += 1;
        }
      } catch (error) {
        alert(error.message || '添加失败');
      }
    },
    speak(w) {
      const text = w.kana && w.kana !== '/' ? w.kana : w.kanji;
      if (!text) return;
      speakJapanese(text, {
        ttsAudioId: w.tts_audio_id,
        entityType: 'word',
        entityId: w.id,
      });
    },
    goReview() {
      this.$router.push('/wordbook/review');
    },
    goSelect() {
      this.$router.push('/wordbook/select');
    },
  },
  mounted() {
    this.loadWordbook();
    this.loadSettings();
  },
};
</script>

<style scoped>
.page-wrap { display: flex; flex-direction: column; gap: 14px; }
.head h1 { margin: 0; color: #0f172a; }
.head p { margin: 6px 0 0; color: #475569; }

.search-box { display: flex; flex-direction: column; gap: 10px; }
.search-form { display: flex; gap: 8px; }
.search-form input {
  flex: 1;
  border: 1px solid #cbd5e1;
  border-radius: 10px;
  padding: 10px 12px;
  font-size: 14px;
}
.btn-primary {
  border: 0;
  border-radius: 10px;
  padding: 10px 16px;
  background: #0f766e;
  color: #fff;
  cursor: pointer;
}
.tool-actions { display: flex; gap: 8px; }

/* 每日背单词数量设置 */
.review-setting {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  padding: 10px 12px;
}
.setting-text { display: flex; flex-direction: column; gap: 2px; }
.setting-label { font-size: 14px; font-weight: 600; color: #0f172a; }
.setting-sub { font-size: 12px; color: #64748b; }
.setting-ops { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.limit-input {
  width: 78px;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  padding: 8px 10px;
  font-size: 14px;
  text-align: center;
}
.btn-save {
  border: 0;
  border-radius: 8px;
  padding: 8px 14px;
  background: #0f766e;
  color: #fff;
  cursor: pointer;
  font-size: 14px;
}
.btn-save:disabled { background: #cbd5e1; cursor: not-allowed; }
.limit-hint { font-size: 12px; color: #0f766e; }
.btn-green {
  border: 0;
  border-radius: 10px;
  padding: 10px 16px;
  background: #16a34a;
  color: #fff;
  cursor: pointer;
  font-size: 14px;
}
.btn-green:disabled { background: #cbd5e1; cursor: not-allowed; }
.btn-blue {
  border: 1px solid #0284c7;
  background: #fff;
  color: #0284c7;
  border-radius: 10px;
  padding: 10px 16px;
  cursor: pointer;
  font-size: 14px;
}

.sub-title { font-weight: 600; color: #334155; margin-top: 4px; }
.empty { color: #64748b; padding: 18px 0; }

.search-results { display: flex; flex-direction: column; gap: 8px; }
.word-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  background: #fff;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  padding: 10px 12px;
  flex-wrap: wrap;
}
.word-main { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
.w-kana { font-size: 17px; font-weight: 700; color: #111827; }
.w-kanji { font-size: 15px; color: #475569; }
.w-ch { font-size: 13px; color: #64748b; }
.word-ops { display: flex; align-items: center; gap: 8px; }
.icon-btn {
  border: 1px solid #cbd5e1;
  background: #fff;
  border-radius: 8px;
  width: 32px;
  height: 32px;
  cursor: pointer;
}
.btn-add {
  border: 0;
  border-radius: 8px;
  padding: 6px 12px;
  background: #16a34a;
  color: #fff;
  cursor: pointer;
}
.tag-added { color: #16a34a; font-size: 13px; font-weight: 600; }
</style>
