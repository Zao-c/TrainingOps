import type { ChapterContext, EscalationInput } from '../../api/client';

export function DifficultyContext({ context }: { context: ChapterContext & Partial<EscalationInput> }) {
  const { current_step_index: index, current_step_title: title } = context;
  const full = context.tried_methods !== undefined;
  return <dl className="assistant-context" aria-label="实训困难上下文">
    <dt>课次</dt><dd>{context.lesson_title}</dd>
    {full && <><dt>任务版本</dt><dd>{context.task_version_id}</dd></>}
    <dt>当前步骤</dt><dd>{index !== null && title ? `第 ${index} 步 · ${title}` : '暂无进行中的步骤'}</dd>
    <dt>已预约工位</dt><dd>{[context.workstation, context.equipment_name].filter(Boolean).join(' · ') || '暂无有效预约'}</dd>
    <dt>AI 提示</dt><dd>{context.ai_hint || '本轮未找到可核实的提示'}</dd>
    {full && <>
      <dt>已尝试的方法</dt><dd>{context.tried_methods || '未填写'}</dd>
      <dt>补充说明</dt><dd>{context.student_note || '未填写'}</dd>
    </>}
  </dl>;
}
