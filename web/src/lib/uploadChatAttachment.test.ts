import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

const native = vi.hoisted(() => ({
  fileFromPicked: vi.fn(),
  uploadFromPath: vi.fn(),
  nativeUploadAvailable: vi.fn(() => true),
}));
vi.mock('$lib/platform/nativePicker', () => native);

import { uploadChatAttachment, UploadUnreachableError } from './api';

const fetchMock = vi.fn();
const posted = () => fetchMock.mock.calls.map(([url]) => url as string);
const picked = () => ({ name: 'a.jpg', size: 1, type: 'image/jpeg', nativePath: 'file:///tmp/a' });

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue({ ok: true, status: 200, json: async () => ({ path: 'p' }) });
  vi.stubGlobal('fetch', fetchMock);
  native.fileFromPicked.mockReset();
  native.fileFromPicked.mockResolvedValue(new File(['x'], 'a.jpg'));
  native.uploadFromPath.mockReset();
  native.uploadFromPath.mockResolvedValue({ status: 200, body: '{"path":"p"}' });
});
afterEach(() => vi.unstubAllGlobals());

describe('uploadChatAttachment', () => {
  it('names an incognito room in the query, and nothing for another', async () => {
    await uploadChatAttachment(new File(['x'], 'a.txt'), 12);
    await uploadChatAttachment(new File(['x'], 'a.txt'));
    expect(posted()[0]).toMatch(/\/api\/chat\/attachments\?room=12$/);
    expect(posted()[1]).toMatch(/\/api\/chat\/attachments$/);
  });

  it('gives the shell the bare address, the only one it takes', async () => {
    await uploadChatAttachment(picked());
    expect(native.uploadFromPath.mock.calls[0][1]).toMatch(/\/api\/chat\/attachments$/);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('posts a picked file itself for an incognito room', async () => {
    await uploadChatAttachment(picked(), 12);
    expect(native.uploadFromPath).not.toHaveBeenCalled();
    expect(posted()[0]).toMatch(/\?room=12$/);
  });

  it('leaves the bytes on the pick when there is no server', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    const pick: ReturnType<typeof picked> & { blob?: File } = picked();
    await expect(uploadChatAttachment(pick, 12)).rejects.toBeInstanceOf(UploadUnreachableError);
    expect(pick.blob).toBeInstanceOf(File);
  });
});
