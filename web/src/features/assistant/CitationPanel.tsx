import { useCallback, useEffect, useRef } from 'react';
import { Alert, Button } from 'antd';
import { Link } from 'react-router-dom';
import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { classroomPath, Loading } from '../learning/components';

export function CitationPanel({ projectId, lessonId, citationId, onSlide }:
  { projectId: string; lessonId: string; citationId: string;
    onSlide: (source: { citationId: string; page: number }) => void }) {
  const load = useCallback(() => api.citation(lessonId, citationId), [lessonId, citationId]);
  const { result, retry } = useResource(citationId, load);
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    panel.current?.focus({ preventScroll: true });
    panel.current?.scrollIntoView({ block: 'start' });
  }, [citationId]);
  useEffect(() => {
    if (result && 'data' in result && result.data.citation.kind === 'slide') {
      onSlide({ citationId, page: result.data.citation.position });
    }
  }, [citationId, onSlide, result]);
  return <section ref={panel} tabIndex={-1} className="surface citation-panel" aria-label="课件出处">
    <header><h2>课件出处</h2><Link to={classroomPath(projectId, lessonId)}>关闭出处</Link></header>
    {!result ? <Loading /> : 'error' in result ? <Alert type="warning" showIcon
      message="出处已变更或暂不可用"
      action={<Button onClick={retry}>重试</Button>} /> :
      <><h3>{result.data.citation.title} · {result.data.citation.locator}</h3>
        <p>{result.data.citation.context_text}</p><small>{result.data.citation.reason}</small></>}
  </section>;
}
