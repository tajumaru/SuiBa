export function maintenance(root: string): void;
export function isUnknownDatabase(name: string, rootName: string, names: ReadonlySet<string>): boolean;
export function verify(root: string, options?: { excludeLifecycle?: boolean }): void;
export function initialize(root: string, confirmation: string): void;
