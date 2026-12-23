import { describe, expect, it } from 'vitest'

import { sanitizeTextForSpeech } from './speech-text'
import { replySentences } from './voice-live-reply'

const streaming = { final: false, sealed: false }
const sealed = { final: true, sealed: true }

// Every way a paragraph can end: ASCII and full-width stops, a closing quote or bracket, nothing, an emoji.
const ENDINGS = ['.', '。', '。」', '」', ')', '', ' 😀']
const BODIES = ['Paragraph one says hello', '北京今天晴', '- first item\n- second item', 'Il pleut à Paris']

/** Every reply of `count` paragraphs over the ending set (bodies rotate per paragraph). */
function replies(count: number): string[][] {
  if (count === 0) {
    return [[]]
  }

  return replies(count - 1).flatMap(prefix =>
    ENDINGS.map(ending => [...prefix, `${BODIES[(prefix.length + count) % BODIES.length]} ${prefix.length}${ending}`])
  )
}

const corpus = [1, 2, 3, 4].flatMap(replies)

const spoken = (paragraphs: string[], state: typeof sealed) =>
  replySentences(paragraphs.join('\n\n'), state).join(' ')

describe('replySentences', () => {
  it('keeps every complete full-width paragraph of a CJK reply, not only the last', () => {
    expect(replySentences('北京今天晴。\n\n上海今天有雨。', sealed)).toEqual(['北京今天晴。', '上海今天有雨。'])
  })

  it('speaks a finished CJK paragraph while the next one is still streaming', () => {
    expect(replySentences('北京今天晴！\n\n上海今天', streaming)).toEqual(['北京今天晴！'])
  })

  it('keeps a quoted paragraph followed by another', () => {
    expect(replySentences('「北京今天晴。」\n\n上海今天有雨。', sealed)).toEqual(['「北京今天晴。」', '上海今天有雨。'])
  })

  it('a paragraph break ends a sentence: every paragraph before the last is spoken while streaming', () => {
    for (const paragraphs of corpus) {
      const said = spoken(paragraphs, streaming)

      for (const paragraph of paragraphs.slice(0, -1)) {
        expect(said, JSON.stringify(paragraphs)).toContain(sanitizeTextForSpeech(paragraph))
      }
    }
  })

  it('a sealed reply loses nothing', () => {
    for (const paragraphs of corpus) {
      const whole = paragraphs.map(sanitizeTextForSpeech).filter(Boolean).join(' ')

      expect(spoken(paragraphs, sealed), JSON.stringify(paragraphs)).toBe(whole)
    }
  })

  it('holds the trailing paragraph back while it streams mid-sentence', () => {
    expect(replySentences('Madrid is cool.\n\nParis is', streaming)).toEqual(['Madrid is cool.'])
  })

  it('strips multiline fenced code blocks with blank lines while preserving subsequent prose', () => {
    const partial = 'Here is the example.\n\n```python\na = 1\n\nprint(42)'
    const complete = `${partial}\n\`\`\`\n\nThe result is forty two.`

    expect(replySentences(partial, streaming)).toEqual(['Here is the example.'])
    expect(replySentences(complete, sealed)).toEqual(['Here is the example.', 'The result is forty two.'])
  })

  it('handles mid-line backticks, 4-backtick nested fences, tilde fences, and inline triple-backtick spans', () => {
    const midLine =
      'Here is the parser.\n\n```python\nmarker = "```"\nprint("Hello world.")\n```\n\nThe result is forty two.'
    const nested =
      'Here is the example.\n\n````markdown\n```python\nprint("Hello world.")\n```\n````\n\nThe result is forty two.'
    const tilde =
      'Here is the example.\n\n~~~python\na = 1\n\nprint("Hello world.")\n~~~\n\nThe result is forty two.'

    expect(replySentences(midLine, sealed)).toEqual(['Here is the parser.', 'The result is forty two.'])
    expect(replySentences(nested, sealed)).toEqual(['Here is the example.', 'The result is forty two.'])
    expect(replySentences(tilde, sealed)).toEqual(['Here is the example.', 'The result is forty two.'])
    expect(replySentences('Use ```foo``` in your config.', sealed)).toEqual(['Use foo in your config.'])
    expect(replySentences('Use ```foo', streaming)).toEqual([])
  })
})
