<script setup>
import { computed, watch } from 'vue'
import { useRoute } from 'vue-router'
import MarkdownIt from 'markdown-it'

const route = useRoute()
const md = new MarkdownIt({ html: false })
const files = import.meta.glob('../journal/[0-9]*.md', { query: '?raw', import: 'default', eager: true })
const posts = Object.entries(files).map(([path, text]) => {
  const slug = path.split('/').pop().slice(0, -3)
  const [first, ...lines] = text.trim().split(/\r?\n/)
  const title = first.match(/^#\s+(.+)/)?.[1]
  return { slug, date: slug.slice(0, 10), title: title || slug.slice(11), body: title ? lines.join('\n') : text }
}).sort((a, b) => b.slug.localeCompare(a.slug))
const post = computed(() => posts.find(item => item.slug === route.params.slug))
watch(() => route.params.slug, () => window.scrollTo(0, 0), { immediate: true })
</script>

<template>
  <section class="journal">
    <template v-if="!route.params.slug">
      <h1>theoryRob 的见闻录</h1>
      <p v-if="!posts.length">还没有文章。</p>
      <RouterLink v-for="item in posts" :key="item.slug" class="entry" :to="'/journal/' + item.slug">
        <time>{{ item.date }}</time>{{ item.title }}
      </RouterLink>
    </template>
    <template v-else>
      <RouterLink to="/journal">← theoryRob 的见闻录</RouterLink>
      <article v-if="post">
        <h1>{{ post.title }}</h1>
        <time>{{ post.date }}</time>
        <div v-html="md.render(post.body)" />
      </article>
      <p v-else>没有找到这篇文章。</p>
    </template>
  </section>
</template>

<style scoped>
.journal { max-width: 680px; margin: 5vh auto; color: #292925; font: 18px/1.95 Georgia, "Songti SC", SimSun, serif; overflow-wrap: anywhere; }
h1 { font-size: clamp(26px, 5vw, 34px); line-height: 1.4; margin: 1em 0 .5em; }
time { color: #606870; font: 14px/1.6 system-ui, sans-serif; font-variant-numeric: tabular-nums; }
.entry { display: flex; align-items: baseline; flex-wrap: wrap; gap: 0 24px; border-top: 1px solid #deded8; padding: 14px 0; }
a { color: inherit; text-decoration: none; }
a:hover { text-decoration: underline; }
article :deep(img) { max-width: 100%; }
article :deep(pre), article :deep(table) { display: block; overflow-x: auto; }
</style>
