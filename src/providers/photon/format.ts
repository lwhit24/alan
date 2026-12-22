import { iMessageFormatConverter } from '@photon-ai/chat-adapter-imessage';
import { parseMarkdown, walkAst, type Root } from 'chat';

const formatter = new iMessageFormatConverter();
type Node = Root | Root['children'][number];

function label(node: Node): string {
  if ('value' in node) return String(node.value);
  return 'children' in node ? node.children.map((child) => label(child as Node)).join('') : '';
}

export function imessageText(markdown: string) {
  return formatter.fromAst(
    walkAst(parseMarkdown(markdown), (node) =>
      node.type === 'link' && label(node) === node.url ? { type: 'text', value: node.url } : node,
    ),
  );
}
