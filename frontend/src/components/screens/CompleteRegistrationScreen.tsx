import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { Eye, EyeOff } from 'lucide-react';
import toast from 'react-hot-toast';
import { motion } from 'framer-motion';
import { authApi } from '../../services/api';
import { useAuthStore } from '../../store/auth';

/* ─── Schema ────────────────────────────────────────────── */
const completeSchema = z.object({
  email: z.string().email('E-mail inválido').optional().or(z.literal('')),
  phone: z.string().optional().or(z.literal('')),
  password: z.string().min(8, 'Mínimo 8 caracteres'),
  password_confirm: z.string(),
}).refine(d => d.password === d.password_confirm, {
  path: ['password_confirm'],
  message: 'As senhas não coincidem',
});

type CompleteForm = z.infer<typeof completeSchema>;

function Field({
  label, error, children,
}: { label: string; error?: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <label className="text-xs font-semibold text-text-2 tracking-wide">{label}</label>
      {children}
      {error && <p className="text-xs text-crit font-medium">{error}</p>}
    </div>
  );
}

/* ─── Completar Cadastro ────────────────────────────────── */
/**
 * Finalização do cadastro de quem entrou com o PIN da oficina: o login só
 * pediu documento + PIN, então aqui o cliente escolhe a senha e (se quiser)
 * informa e-mail/telefone. Depois disto entra no app normalmente — e o
 * cadastro fica sincronizado com o que a oficina já tinha.
 */
export function CompleteRegistrationScreen() {
  const navigate = useNavigate();
  const { session, setSession } = useAuthStore();
  const [showPw, setShowPw] = useState(false);
  const { register, handleSubmit, formState: { errors, isSubmitting } } = useForm<CompleteForm>({
    resolver: zodResolver(completeSchema),
  });

  const onSubmit = async (data: CompleteForm) => {
    try {
      await authApi.completeRegistration({
        password: data.password,
        password_confirm: data.password_confirm,
        email: data.email || undefined,
        phone: data.phone || undefined,
      });
      if (session) {
        // Cadastro finalizado: destrava o app (e o PIN foi destruído no backend).
        setSession({
          ...session,
          email: data.email || session.email || '',
          registration_complete: true,
        });
      }
      toast.success('Cadastro completo! Bem-vindo(a) 🎉');
      navigate('/', { replace: true });
    } catch (err: any) {
      toast.error(err.response?.data?.detail || 'Não foi possível concluir o cadastro');
    }
  };

  return (
    <div className="min-h-screen max-w-[430px] mx-auto flex flex-col"
         style={{ background: 'linear-gradient(160deg, #1A1A1A 0%, #111111 50%, #0D0D0D 100%)' }}>
      <motion.div
        initial={{ opacity: 0, y: 20 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.3, ease: [0.22, 1, 0.36, 1] }}
        className="flex-1 bg-white rounded-t-[32px] mt-20 px-6 pt-8 pb-10 flex flex-col gap-6 overflow-y-auto"
      >
        <div>
          <h2 className="text-2xl font-bold text-text tracking-tight">Complete seu cadastro</h2>
          <p className="text-sm text-text-muted mt-1 leading-relaxed">
            Você entrou com o PIN da oficina. Agora escolha uma senha para acessar o app
            {session?.name ? `, ${session.name.split(' ')[0]}` : ''} — e, se quiser,
            informe seu e-mail para recuperar a senha depois.
          </p>
          <div className="mt-3 rounded-xl border border-crit/25 bg-crit/5 px-4 py-3
                          text-xs font-semibold text-crit leading-relaxed">
            🔒 Por motivos de segurança, você não poderá usar o app enquanto não
            terminar o registro. Ao concluir, o PIN de pré-cadastro é apagado e a
            conta deixa de ser acessível por ele.
          </div>
        </div>

        <form onSubmit={handleSubmit(onSubmit)} className="flex flex-col gap-4">
          <Field label="E-mail (opcional)" error={errors.email?.message}>
            <input
              type="email"
              placeholder="seu@email.com"
              autoComplete="email"
              className="w-full px-4 py-3.5 rounded-xl border-[1.5px] text-sm font-medium text-text bg-white
                         outline-none transition-all placeholder:text-text-ghost font-sans border-border focus:border-brand"
              {...register('email')}
            />
          </Field>

          <Field label="Telefone (opcional)" error={errors.phone?.message}>
            <input
              type="tel"
              placeholder="(11) 99999-9999"
              autoComplete="tel"
              className="w-full px-4 py-3.5 rounded-xl border-[1.5px] text-sm font-medium text-text bg-white
                         outline-none transition-all placeholder:text-text-ghost font-sans border-border focus:border-brand"
              {...register('phone')}
            />
          </Field>

          <Field label="Senha" error={errors.password?.message}>
            <div className="relative flex items-center">
              <input
                type={showPw ? 'text' : 'password'}
                placeholder="Mínimo 8 caracteres"
                autoComplete="new-password"
                className="w-full px-4 py-3.5 pr-11 rounded-xl border-[1.5px] text-sm font-medium text-text bg-white
                           outline-none transition-all placeholder:text-text-ghost font-sans border-border focus:border-brand"
                {...register('password')}
              />
              <button type="button" onClick={() => setShowPw(!showPw)}
                className="absolute right-3.5 text-text-subtle hover:text-text transition-colors p-1">
                {showPw ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </Field>

          <Field label="Confirmar senha" error={errors.password_confirm?.message}>
            <input
              type="password"
              placeholder="Repita a senha"
              autoComplete="new-password"
              className="w-full px-4 py-3.5 rounded-xl border-[1.5px] text-sm font-medium text-text bg-white
                         outline-none transition-all placeholder:text-text-ghost font-sans border-border focus:border-brand"
              {...register('password_confirm')}
            />
          </Field>

          <button
            type="submit"
            disabled={isSubmitting}
            className="w-full py-4 bg-brand rounded-2xl text-white text-base font-bold mt-2
                       disabled:opacity-50 active:scale-[0.97] transition-all
                       hover:bg-brand-dark shadow-md shadow-brand/20"
          >
            {isSubmitting ? 'Salvando...' : 'Concluir cadastro'}
          </button>
          {/* Sem "preencher depois": o cadastro precisa ser concluído para o
              app ser liberado (ver RequireAuth em App.tsx e a trava no backend). */}
        </form>
      </motion.div>
    </div>
  );
}