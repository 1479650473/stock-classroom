<script setup lang="ts">
import { useRoute } from 'vue-router'
import Icon from './Icon.vue'
import { NAV } from '@/lib/nav'
import { isTauri } from '@/lib/tauri'

defineProps<{ rail?: boolean }>()
const route = useRoute()
</script>

<template>
  <nav class="sidenav" :class="{ 'is-rail': rail }">
    <div v-for="(group, gi) in NAV" :key="gi" class="group">
      <div v-if="group.label" class="group-label">{{ group.label }}</div>
      <router-link
        v-for="item in group.items"
        :key="item.path"
        :to="item.path"
        class="nav-item"
        :class="{ active: route.path === item.path }"
        :title="item.hint || item.title"
      >
        <span class="bar" />
        <Icon :name="item.icon" :size="17" class="ic" />
        <span class="txt">{{ item.title }}</span>
      </router-link>
    </div>
    <div class="spacer" />
    <div class="foot muted">v5.3 · {{ isTauri() ? '桌面端' : 'Web' }}</div>
  </nav>
</template>

<style scoped>
.sidenav {
  width: var(--nav-w);
  flex: none;
  background: var(--bg-panel);
  border-right: 1px solid var(--border-soft);
  display: flex;
  flex-direction: column;
  padding: var(--sp-3) var(--sp-2);
  overflow-y: auto;
}
.group { margin-bottom: var(--sp-3); }
.group-label {
  font-size: var(--fs-xs);
  color: var(--text-faint);
  letter-spacing: 1.5px;
  padding: var(--sp-2) var(--sp-3);
  text-transform: none;
}
.nav-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  padding: 9px var(--sp-3);
  margin: 2px 0;
  border-radius: var(--radius-sm);
  color: var(--text-sub);
  font-size: var(--fs-md);
  transition: background var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease);
  /* 应用启动时导航依次滑入（比整列"啪"地出现有生气） */
  animation: m-slide-right var(--dur) var(--ease-out) both;
  animation-delay: calc(var(--ni, 0) * 26ms);
}
.nav-item .ic {
  color: var(--text-faint);
  transition: color var(--dur-fast);
  /* 图标再晚 60ms 跟上，做出"文字先到、图标跟上"的层次 */
  animation: m-fade-in var(--dur) var(--ease-out) both;
  animation-delay: calc(var(--ni, 0) * 26ms + 60ms);
}
/* 逐项延迟：静态展开（比 JS 计算省，且首帧就是对的） */
.nav-item:nth-of-type(1) { --ni: 0; }
.nav-item:nth-of-type(2) { --ni: 1; }
.nav-item:nth-of-type(3) { --ni: 2; }
.nav-item:nth-of-type(4) { --ni: 3; }
.nav-item:nth-of-type(5) { --ni: 4; }
.nav-item:nth-of-type(6) { --ni: 5; }
.nav-item:nth-of-type(7) { --ni: 6; }
.nav-item:nth-of-type(8) { --ni: 7; }
.nav-item:nth-of-type(9) { --ni: 8; }
.nav-item:nth-of-type(10) { --ni: 9; }
:root[data-motion='reduced'] .nav-item,
:root[data-motion='reduced'] .nav-item .ic { animation: none; }
.nav-item:hover { background: var(--bg-raised); color: var(--text); transform: translateX(2px); }
.nav-item { will-change: transform; }
.nav-item:hover .ic { color: var(--text); }
.nav-item.active {
  /* 激活态：金色右渐隐底 + 内描边，比纯色块更"有材质" */
  background: linear-gradient(90deg, var(--gold-dim), transparent 92%);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--gold) 16%, transparent);
  color: var(--gold);
  font-weight: 600;
}
.nav-item.active .ic { color: var(--gold); }
.nav-item .bar {
  position: absolute; left: 0; top: 20%; bottom: 20%;
  width: 3px; border-radius: 2px; background: transparent;
  transition: background var(--dur-fast);
}
.nav-item.active .bar {
  /* 与 SectionCard 标题记号同一套 --tick 渐变，形成全站统一的"金线"语言 */
  background: var(--tick);
  box-shadow: 0 0 10px color-mix(in srgb, var(--gold) 60%, transparent);
  /* 当前页指示条轻微呼吸 —— 让"我在哪"这件事持续可见但不吵 */
  animation: m-breathe 3.2s var(--ease) infinite;
}
:root[data-motion='reduced'] .nav-item.active .bar { animation: none; }
.nav-item .txt { flex: 1; }
.spacer { flex: 1; }
.foot { font-size: var(--fs-xs); text-align: center; padding: var(--sp-2); letter-spacing: 0.5px; }

/* 对话态：侧栏收成图标 rail，弱化非对话功能（DSH 单界面感） */
.sidenav.is-rail { width: 58px; padding: 10px 6px; }
.sidenav.is-rail .group { width: 100%; margin-bottom: 6px; }
.sidenav.is-rail .group-label,
.sidenav.is-rail .txt,
.sidenav.is-rail .foot { display: none; }
.sidenav.is-rail .nav-item {
  justify-content: center;
  padding: 10px 0;
  width: 100%;
}
.sidenav.is-rail .nav-item:hover { transform: none; }
.sidenav.is-rail .nav-item .bar {
  top: 50%;
  height: 16px;
  transform: translateY(-50%);
}
</style>
