import { useEffect, useRef, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { CheckCircle2, XCircle, Loader2, Store } from 'lucide-react';
import { oficinasApi } from '../../services/api';
import type { ResultadoConvite } from '../../types';

// Tela do fluxo "convite da oficina": o QR code impresso/exibido pela oficina aponta
// para /convite/<código>. Abrir este link já logado confirma o vínculo na hora; sem
// login o guard (RequireAuth) manda para o /login e volta pra cá depois (location.state.from).

type Status = 'loading' | 'ok' | 'ja-vinculado' | 'erro';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function OficinaConviteScreen() {
  const { codigo } = useParams<{ codigo: string }>();
  const navigate = useNavigate();
  const [status, setStatus] = useState<Status>('loading');
  const [resultado, setResultado] = useState<ResultadoConvite | null>(null);
  const [mensagem, setMensagem] = useState('');
  const ran = useRef(false);

  useEffect(() => {
    if (!codigo || !UUID_RE.test(codigo)) {
      setStatus('erro');
      setMensagem('Este convite é inválido. Peça um novo à oficina.');
      return;
    }
    if (ran.current) return;
    ran.current = true; // evita rodar 2x no StrictMode
    oficinasApi.useInvite(codigo)
      .then(({ data }) => {
        setResultado(data);
        setStatus(data.codigo === 'ja_vinculado' ? 'ja-vinculado' : 'ok');
      })
      .catch((err) => {
        const detail = (err?.response?.data as { detail?: string } | undefined)?.detail;
        setMensagem(detail || 'Não foi possível usar este convite agora. Tente novamente em instantes.');
        setStatus('erro');
      });
  }, [codigo]);

  return (
    <div className="min-h-screen flex items-center justify-center px-6"
         style={{ background: '#F7F6F3' }}>
      <div className="w-full max-w-[400px] bg-white rounded-[28px] px-6 py-8 flex flex-col gap-5 animate-fade-up
                      shadow-[0_8px_32px_rgba(0,0,0,0.08)]">
        <div className="flex flex-col items-center text-center gap-3">
          {status === 'loading' && (
            <>
              <Loader2 size={40} color="var(--brand)" className="animate-spin" />
              <h2 className="text-xl font-bold text-text">Confirmando seu convite…</h2>
            </>
          )}

          {(status === 'ok' || status === 'ja-vinculado') && (
            <>
              <div className="w-16 h-16 rounded-full flex items-center justify-center"
                   style={{ background: 'rgba(22,128,60,0.1)' }}>
                <CheckCircle2 size={34} color="#16803C" />
              </div>
              <h2 className="text-2xl font-bold text-text tracking-tight">
                {status === 'ok' ? 'Você entrou na oficina!' : 'Você já está nesta oficina'}
              </h2>
              {resultado?.oficina?.nome && (
                <div className="flex items-center gap-2 px-4 py-2.5 rounded-2xl"
                     style={{ background: 'var(--brand-tint, rgba(204,20,0,0.08))' }}>
                  <Store size={18} color="var(--brand)" />
                  <span className="text-sm font-semibold text-text">{resultado.oficina.nome}</span>
                </div>
              )}
              <p className="text-sm text-text-muted leading-relaxed max-w-[280px]">
                {status === 'ok'
                  ? 'A oficina agora pode te encontrar no app dela. Você pode agendar serviços direto pelo RevisaCar.'
                  : 'Seu vínculo com esta oficina já estava ativo — nada mudou.'}
              </p>
              <button onClick={() => navigate('/', { replace: true })}
                      className="w-full py-4 mt-2 bg-brand rounded-2xl text-white text-base font-bold
                                 active:scale-[0.97] transition-all hover:bg-brand-dark">
                Ir para o início
              </button>
            </>
          )}

          {status === 'erro' && (
            <>
              <div className="w-16 h-16 rounded-full flex items-center justify-center"
                   style={{ background: 'var(--brand-tint)' }}>
                <XCircle size={34} color="var(--brand)" />
              </div>
              <h2 className="text-2xl font-bold text-text tracking-tight">Convite não aceito</h2>
              <p className="text-sm text-text-muted leading-relaxed max-w-[280px]">{mensagem}</p>
              <button onClick={() => navigate('/', { replace: true })}
                      className="w-full py-4 mt-2 bg-brand rounded-2xl text-white text-base font-bold
                                 active:scale-[0.97] transition-all hover:bg-brand-dark">
                Voltar ao início
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}