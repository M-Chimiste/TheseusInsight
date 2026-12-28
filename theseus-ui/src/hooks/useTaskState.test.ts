import { beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { useTaskState } from './useTaskState';

const mocks = vi.hoisted(() => ({
  getActiveTasks: vi.fn(),
  getTaskStatus: vi.fn(),
  useWebSocket: vi.fn(),
}));

vi.mock('../services/api', () => ({ taskApi: {
  getActiveTasks: mocks.getActiveTasks,
  getTaskStatus: mocks.getTaskStatus,
} }));
vi.mock('./useWebSocket', () => ({ useWebSocket: mocks.useWebSocket }));

describe('useTaskState newsletter recovery', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    mocks.useWebSocket.mockReturnValue({ lastMessage: null });
  });

  it.each(['newsletter', 'custom_newsletter', 'profile_newsletter', 'custom_newsletter_run'])(
    'restores a %s task from the server without browser session state',
    async (taskType) => {
      const recoveredTask = {
        task_id: 'interrupted-newsletter',
        task_type: taskType,
        status: 'processing',
        current_step: 'extracting',
        progress: 35,
        message: 'Extracting selected papers',
      };
      // Match the server's task_types filtering so an omitted handler type
      // cannot be recovered merely because the test returns it unconditionally.
      mocks.getActiveTasks.mockImplementation(async (taskTypes: string[]) => ({
        data: { active_tasks: taskTypes.includes(taskType) ? [recoveredTask] : [] },
      }));

      const { result } = renderHook(() => useTaskState('newsletter'));

      await waitFor(() => expect(result.current.isCheckingForActiveTasks).toBe(false));
      expect(result.current.taskState).toMatchObject({
        taskId: recoveredTask.task_id,
        isRunning: true,
        status: 'processing',
        currentStep: 'extracting',
        progress: 35,
      });
      expect(mocks.useWebSocket).toHaveBeenLastCalledWith(recoveredTask.task_id, 'newsletter');
      expect(mocks.getTaskStatus).not.toHaveBeenCalled();
    },
  );
});
