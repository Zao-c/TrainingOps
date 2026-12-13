import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { CourseCards, Loading, ReadError } from './components';

export function CourseList({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const { result, retry } = useResource('courses', api.courses);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;
  return <section>
    <header className="page-title"><h1>我的课程</h1><p>{result.data.courses.length} 门课程</p></header>
    <CourseCards courses={result.data.courses} />
  </section>;
}
