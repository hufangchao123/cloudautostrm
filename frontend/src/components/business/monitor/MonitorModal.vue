<script setup lang="ts">
import type { Component } from 'vue'
import { SlidersHorizontal } from 'lucide-vue-next'
import BaseModal from '@/components/ui/BaseModal.vue'

defineProps<{
  open: boolean
  title: string
  subtitle?: string
  /** 可选头部圆角图标徽章，默认使用 SlidersHorizontal 与「手动整理」风格一致 */
  icon?: Component
  /** 内层容器最大宽度，直接传 tailwind 类，如 max-w-4xl */
  width?: string
  /** 外层遮罩层级类，默认 z-[80]；嵌套在更高层级看板弹窗内可传 z-[90] */
  zClass?: string
}>()

const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <BaseModal
    :open="open"
    :title="title"
    :subtitle="subtitle"
    :icon="icon || SlidersHorizontal"
    :width="width || 'max-w-[740px]'"
    :z-class="zClass || 'z-[80]'"
    @close="emit('close')"
  >
    <slot />
    <template v-if="$slots.footer" #footer>
      <slot name="footer" />
    </template>
  </BaseModal>
</template>
