// @vitest-environment jsdom
import React from 'react';
import {afterEach,beforeEach,describe,expect,it,vi} from 'vitest';
import {cleanup,fireEvent,render,screen,waitFor} from '@testing-library/react';
import {Studio} from '../src/Studio';
import {discussStudio,launchStudio} from '../src/api/client';

vi.mock('../src/api/client',()=>({
  discussStudio:vi.fn(),
  confirmStudioLaunch:vi.fn(),
  launchStudio:vi.fn(),
  getStudioLaunch:vi.fn(),
}));
const mockDiscuss=vi.mocked(discussStudio);
const mockLaunch=vi.mocked(launchStudio);
let counter=0;

beforeEach(()=>{
  if(!window.localStorage){
    const values=new Map<string,string>();
    Object.defineProperty(window,'localStorage',{configurable:true,value:{
      get length(){return values.size;},clear:()=>values.clear(),getItem:(key:string)=>values.get(key)??null,
      key:(index:number)=>[...values.keys()][index]??null,removeItem:(key:string)=>values.delete(key),
      setItem:(key:string,value:string)=>values.set(key,String(value)),
    } as Storage});
  }
  window.localStorage.clear();
  mockDiscuss.mockReset();
  mockLaunch.mockReset();
  counter=0;
  if(!globalThis.crypto.randomUUID){
    Object.defineProperty(globalThis.crypto,'randomUUID',{configurable:true,value:()=>`chat-${++counter}-0000-0000-0000-000000000000`});
  }
  // Reproduce the user-reported browser behavior: scrollIntoView returns a Promise.
  Object.defineProperty(HTMLElement.prototype,'scrollIntoView',{
    configurable:true,value:()=>Promise.resolve(),
  });
});
afterEach(()=>{cleanup()});

describe('Studio chat desktop runtime',()=>{
  it('mounts and unmounts without React trying to call a Promise as effect cleanup',()=>{
    const {unmount}=render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
    expect(screen.getByText('С чего начнём?')).toBeTruthy();
    expect(()=>unmount()).not.toThrow();
  });

  it('opens multiple blank chats and can return to an earlier chat',()=>{
    render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
    fireEvent.click(screen.getByRole('button',{name:'Новый чат'}));
    fireEvent.click(screen.getByRole('button',{name:'Новый чат'}));
    const threads=screen.getAllByRole('button',{name:/^◷\s*Новый чат$/});
    expect(threads).toHaveLength(2);
    fireEvent.click(threads[1]);
    expect(screen.getByText('С чего начнём?')).toBeTruthy();
  });

  it('can choose Supervised before sending a first message without launching Engine',()=>{
    render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
    const supervised=screen.getByRole('button',{name:'Supervised'});
    fireEvent.click(supervised);
    expect(supervised.getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByText('С чего начнём?')).toBeTruthy();
    expect(mockDiscuss).not.toHaveBeenCalled();
  });

  it('sends a real request, surfaces failures and retries without fabricating a response',async()=>{
    mockDiscuss.mockRejectedValueOnce(new Error('Codex app-server недоступен'));
    mockDiscuss.mockResolvedValueOnce({reply:'Давай определим метрику.',draft:null,provider:'codex_cli',model_called:true});
    render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
    fireEvent.change(screen.getByRole('textbox',{name:'Сообщение в чате'}),{target:{value:'Улучшим RAG-поиск'}});
    fireEvent.click(screen.getByRole('button',{name:'Отправить'}));
    await waitFor(()=>expect(screen.getByText('Не удалось получить ответ')).toBeTruthy());
    expect(mockDiscuss).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button',{name:'Повторить'}));
    await waitFor(()=>expect(screen.getByText('Давай определим метрику.')).toBeTruthy());
    expect(mockDiscuss).toHaveBeenCalledTimes(2);
    expect(mockDiscuss.mock.calls[1][1].message).toBe('Улучшим RAG-поиск');
    expect(document.querySelectorAll('.studio-transcript-turn.turn-user')).toHaveLength(1);
  });

  it('shows an engine failure reason and directs the operator to persisted campaign evidence',async()=>{
    mockDiscuss.mockResolvedValue({reply:'План готов.',provider:'codex_cli',model_called:true,draft:{
      goal:'Improve retrieval precision with a measured DEV evaluation',
      budgets:{max_experiments:4,max_attempts:7,max_agent_calls:18,max_evaluator_calls:16,deadline_seconds:14400},
      missing:[],ready_for_bootstrap:true,
    }});
    mockLaunch.mockResolvedValue({request_id:'ui-test-12345678',campaign_id:'c-123',phase:'FAILED',mode:'full_auto',exit_code:2,
      note:'Engine exited with code 2; check Mission Control for the persisted campaign outcome.'});
    render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
    fireEvent.change(screen.getByRole('textbox',{name:'Сообщение в чате'}),{target:{value:'Улучшим точность поиска'}});
    fireEvent.click(screen.getByRole('button',{name:'Отправить'}));
    await screen.findByText('План готов.');
    fireEvent.click(screen.getByRole('button',{name:'Посмотреть план'}));
    fireEvent.click(screen.getByRole('button',{name:'Начать исследование'}));
    expect(await screen.findByText('Запуск завершился с ошибкой')).toBeTruthy();
    fireEvent.click(screen.getByRole('button',{name:'Подробнее'}));
    expect(screen.getByText(/Engine exited with code 2/)).toBeTruthy();
    expect(screen.getAllByRole('button',{name:'Открыть Mission Control'}).length).toBeGreaterThan(0);
  });
});
describe('Studio mobile navigation',()=>{
  it('starts with a closed sidebar on small screens and closes the overlay explicitly',()=>{
    const previous=window.matchMedia;
    Object.defineProperty(window,'matchMedia',{configurable:true,value:(query:string)=>({
      matches:query==='(max-width: 760px)',media:query,addListener:()=>{},removeListener:()=>{},
      addEventListener:()=>{},removeEventListener:()=>{},dispatchEvent:()=>false,
    })});
    try {
      render(<Studio token="" onBack={()=>{}} onOpenCampaign={()=>{}}/>);
      expect(screen.queryByRole('button',{name:'Закрыть историю чатов'})).toBeNull();
      fireEvent.click(screen.getByRole('button',{name:'Показать историю чатов'}));
      const scrim=screen.getByRole('button',{name:'Закрыть историю чатов'});
      expect(scrim).toBeTruthy();
      fireEvent.click(scrim);
      expect(screen.queryByRole('button',{name:'Закрыть историю чатов'})).toBeNull();
    } finally {
      cleanup();
      Object.defineProperty(window,'matchMedia',{configurable:true,value:previous});
    }
  });
});
