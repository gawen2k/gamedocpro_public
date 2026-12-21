import { projectRequest, projectWrittenEvent, type ProjectWritten } from './project';
import type { StructureResource, StructureScope } from './projectStructure';
import type { BaseWorldLink, BaseWorldView } from '../../../packages/contracts/http-types';

export type { BaseWorldLink, BaseWorldView };

const states = new Set(['none', 'available', 'inaccessible', 'unavailable']);
const path = (scope: StructureScope) => `/projects/${encodeURIComponent(scope.projectId)}/base-world`;

/** The base world of a project (ADR 0127); null when the response is not this contract. */
export async function readBaseWorld(scope: StructureScope, signal?: AbortSignal): Promise<BaseWorldView | null> {
  const value = await projectRequest<BaseWorldView>(path(scope), { signal });
  return states.has(value.state) && Array.isArray(value.resources) ? value : null;
}

/** Saves the link (or removes it with null) in project.yaml as an uncommitted change. */
export async function saveBaseWorld(scope: StructureScope, base: BaseWorldLink | null, digest: string): Promise<void> {
  await projectRequest(path(scope), {
    method: 'PUT', key: crypto.randomUUID(),
    body: { request_id: `req_${crypto.randomUUID().replaceAll('-', '')}`, base, expected_digest: digest },
  });
}

/** Runs ``changed`` after this screen saved another base world link for the project. */
export function onBaseWorldSaved(scope: StructureScope, changed: () => void): () => void {
  const written = (event: Event) => {
    const detail = (event as CustomEvent<ProjectWritten>).detail;
    if (detail?.projectId === scope.projectId && detail.path === '/base-world') changed();
  };
  window.addEventListener(projectWrittenEvent, written);
  return () => window.removeEventListener(projectWrittenEvent, written);
}

/** Markdown link another project's document uses to point at this resource. */
export function baseWorldMarkdownLink(projectId: string, resource: Pick<StructureResource, 'id' | 'kind' | 'title'>): string {
  return `[${resource.title.replace(/[\\[\]]/g, '\\$&')}](gd://project/${projectId}/${resource.kind}/${resource.id})`;
}
